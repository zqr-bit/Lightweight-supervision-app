"""9a8af2f 复验反例。仅使用临时数据与模拟发送。"""
import pytest

from app import drafts, jobs, workflow as wf
from conftest import dt, login
from test_full_closure import step, upload_proof, build_task
from test_reminders import _task
from test_review_regressions import ADMIN, WORKER, NOW, ITEM


def save_close(conn, tid, mark, text, proof_ids, previous=None):
    body = dict(note=text,revision=mark*32,version=wf.get_task_row_or_404(conn,tid)["version"],
                uploaded=[dict(file_id=fid,name=f"{fid}.txt",size=1) for fid in proof_ids])
    drafts.save(conn,wf.user_context(conn,WORKER),f"fill-{tid}-close",
                dict(body=body,userid=WORKER,previous=previous))
    return body


def test_14_old_proof_never_follows_project(conn,client):
    tid = build_task(conn,"working")
    old = upload_proof(conn,tid,WORKER)
    save_close(conn,tid,"a","甲材料",[old])
    step(conn,tid,ADMIN,"amend",NOW,payload={"title":"乙项目付款"})
    login(client,WORKER)
    page = client.get(f"/tasks/{tid}/fill?mode=close")
    assert not page.context["draft"] and page.context["previous_draft"]["note"]=="甲材料"
    assert "闭环测试事项" in page.text and "乙项目付款" in page.text
    with pytest.raises(wf.AppError) as error:
        step(conn,tid,WORKER,"submit_close",NOW,note="甲材料",file_ids=[old])
    assert error.value.code=="PROOF_CHANGED"
    with pytest.raises(wf.AppError):
        save_close(conn,tid,"b","旧页面",[old])
    fresh = upload_proof(conn,tid,WORKER)
    step(conn,tid,WORKER,"submit_close",NOW,note="乙材料",file_ids=[fresh])
    step(conn,tid,"liqiang","approve_dept",NOW)
    assert step(conn,tid,ADMIN,"approve_final",NOW)["stage"]=="closed"


@pytest.mark.parametrize("mode",["close","progress"])
def test_15_stale_editor_cannot_submit(conn,client,mode):
    tid = build_task(conn,"working")
    key = f"fill-{tid}-{mode}"
    ids = [upload_proof(conn,tid,WORKER),upload_proof(conn,tid,WORKER,"盖章.txt")] if mode=="close" else []
    login(client,WORKER)
    for i,rev in enumerate(("a","b")):
        body = dict(revision=rev*32,note=rev,uploaded=[{"file_id":f} for f in ids[:i+1]],version=2)
        assert client.post("/api/v1/drafts/"+key,json=dict(userid=WORKER,body=body,previous="a"*32 if i else None)).status_code == 200
    action = "submit_close" if ids else "report"
    url = f"/api/v1/tasks/{tid}/actions"
    for marker in ["a"*32,None,"b"*32]:
        result = client.post(url,json=dict(action=action,version=2,note="a",file_ids=ids[:1],draft_revision=marker))
        assert result.status_code==409 and result.json()["code"]=="DRAFT_CONFLICT"
        assert drafts.load(conn,WORKER,key)["note"]=="b"
        assert not [e for e in wf.list_events(conn,tid) if e["action"]==action]
    result = client.post(url,json=dict(action=action,version=2,note="b",file_ids=ids,draft_revision="b"*32))
    assert result.status_code==200 and not drafts.load(conn,WORKER,key)
    submitted = [e for e in wf.list_events(conn,tid) if e["action"]==action]
    assert len(submitted)==1 and len(submitted[0]["files"])==len(ids)


def test_16_corrected_description_and_batch_error(conn,client):
    login(client,ADMIN)
    text="工程管理部主办，星海工作组协办。组织设备验收，2027年1月31日前完成。"
    checked=client.post("/api/v1/minutes/check-helpers",json=dict(description=text))
    assert checked.status_code==200 and checked.json()["unmatched_helpers"]==["星海工作组"]
    item = dict(ITEM,description=text)
    r = client.post("/api/v1/tasks/batch",json=dict(items=[ITEM,item]))
    assert r.status_code==422 and r.json()["item_index"]==1 and r.json()["unmatched_helpers"]==["星海工作组"]
    assert not conn.execute("SELECT id FROM tasks").fetchone()
    item.update(helper_decision="selected",unmatched_helpers=["星海工作组"])
    result=client.post("/api/v1/tasks/batch",json=dict(items=[item]))
    assert result.status_code==201
    assert conn.execute("SELECT count(*) n FROM notifications WHERE kind='helper_notice'").fetchone()["n"]==1
    assert conn.execute("SELECT description FROM tasks").fetchone()["description"]==text


def test_17_worker_change_resets_only_current_period(conn):
    tid=build_task(conn,"dept_review",due_on="2026-11-17")
    step(conn,tid,"liqiang","reject",dt(2026,11,16),note="材料有误")
    step(conn,tid,ADMIN,"amend",dt(2026,11,19),payload=dict(assignee_id="chenjie"))
    t=wf.get_task_detail(conn,wf.user_context(conn,"chenjie"),tid)
    assert t["last_submit_close_at"] is None and t["assignee_submitted_on_time"] is None
    assert t["latest_note"] is None and t["previous_submission"]["actor_id"]==WORKER
    assert wf.compute_stats(conn,"2026-11-18")["totals"]["submitted_on_time"]==1
    assert wf.compute_stats(conn,"2026-11-19")["totals"]["submitted_on_time"]==0


def test_17_typo_and_new_annual_project(conn):
    tid=_task(conn,type_id=3,due="2027-12-31",created=(2027,1,1,9,0))
    step(conn,tid,WORKER,"report",dt(2027,1,3),note="甲报告")
    step(conn,tid,"liqiang","confirm_progress",dt(2027,1,4))
    step(conn,tid,ADMIN,"amend",dt(2027,1,4,12),payload=dict(title="周例会督办事宜",correction_only=True))
    assert jobs.generate_reminders(conn,dt(2027,1,5,10))["planned"]==0
    step(conn,tid,ADMIN,"amend",dt(2027,1,5,11),payload=dict(title="乙项目发票复核"))
    assert jobs.generate_reminders(conn,dt(2027,1,5,12))["planned"]==2
    assert wf.home_data(conn,wf.user_context(conn,WORKER),today=dt(2027,1,5).date())["todo"][0]["id"]==tid
    assert jobs.dispatch_pending(conn,dt(2027,1,5,12))["sent"]==2
    assert jobs.generate_reminders(conn,dt(2027,1,8,10))["planned"]==0
    assert jobs.generate_reminders(conn,dt(2027,1,8,12))["planned"]==2


@pytest.mark.parametrize("sent",[False,True])
def test_18_one_notice_per_confirmation_window(conn,sent):
    tid=_task(conn,type_id=3,due="2027-12-31",created=(2027,1,1,9,0))
    step(conn,tid,WORKER,"report",dt(2027,1,5,10),notify=True,note="进度")
    if sent:
        jobs.dispatch_pending(conn,dt(2027,1,5,10))
    assert jobs.generate_reminders(conn,dt(2027,1,5,11))["planned"]==0
    jobs.dispatch_pending(conn,dt(2027,1,5,11))
    assert conn.execute("SELECT count(*) n FROM notifications WHERE status='sent'").fetchone()["n"]==1
    follow_hour=10 if sent else 11
    assert jobs.generate_reminders(conn,dt(2027,1,8,follow_hour-1,59))["planned"]==0
    assert jobs.generate_reminders(conn,dt(2027,1,8,follow_hour))["planned"]==1
    assert jobs.dispatch_pending(conn,dt(2027,1,8,follow_hour))["sent"]==1
    step(conn,tid,"liqiang","confirm_progress",dt(2027,1,8,11))
    assert jobs.generate_reminders(conn,dt(2027,1,8,12))["planned"]==0


def test_14_upgrade_with_unversioned_material(conn):
    from app import db
    tid = build_task(conn,"working")
    old = upload_proof(conn,tid,WORKER)
    save_close(conn,tid,"a","旧项目",[old])
    wf.snapshot_task(conn,wf.get_task_row_or_404(conn,tid),NOW)
    conn.execute("UPDATE tasks SET version=3,title='乙项目' WHERE id=?",(tid,))
    wf._insert_event(conn,tid,"amend",ADMIN,"更正：标题由「旧项目」改为「乙项目」","working","working",NOW)
    conn.execute("DELETE FROM app_settings WHERE key='work_rounds_v1'")
    db.init_db()
    db.init_db()
    assert not drafts.load(conn,WORKER,f"fill-{tid}-close")
    with pytest.raises(wf.AppError, match="变更前"):
        step(conn,tid,WORKER,"submit_close",NOW,note="旧项目",file_ids=[old])
    fresh=upload_proof(conn,tid,WORKER)
    assert step(conn,tid,WORKER,"submit_close",NOW,note="本次",file_ids=[fresh])["stage"]=="dept_review"


def test_15_concurrent_modes_only_remove_submitted_draft(conn):
    tid=build_task(conn,"working")
    uid=wf.user_context(conn,WORKER)
    progress=dict(note="进展",version=2,revision="c"*32)
    drafts.save(conn,uid,f"fill-{tid}-progress",dict(userid=WORKER,body=progress))
    fid=upload_proof(conn,tid,WORKER)
    save_close(conn,tid,"b","齐全",[fid])
    step(conn,tid,WORKER,"submit_close",NOW,note="齐全",file_ids=[fid],payload=dict(draft_revision="b"*32))
    assert drafts.load(conn,WORKER,f"fill-{tid}-progress")==progress


def test_18_new_round_and_reviewer_have_their_own_requests(conn):
    tid=_task(conn,type_id=3,due="2027-12-31",created=(2027,1,1,9,0))
    for day in (5,6):
        step(conn,tid,WORKER,"report",dt(2027,1,day,10),notify=True,note="填报")
        assert jobs.generate_reminders(conn,dt(2027,1,day,11))["planned"]==0
        assert jobs.dispatch_pending(conn,dt(2027,1,day,11))["sent"]==1
        if day==5:
            step(conn,tid,"liqiang","reject",dt(2027,1,5,12),note="补充")
    step(conn,tid,ADMIN,"reassign_reviewer",dt(2027,1,6,13),notify=True,reviewer_id="chenjie")
    assert jobs.generate_reminders(conn,dt(2027,1,6,14))["planned"]==0
    jobs.dispatch_pending(conn,dt(2027,1,6,14))
    assert conn.execute("SELECT COUNT(*) AS n FROM notifications WHERE recipient_id='chenjie' AND status='sent'").fetchone()["n"]==1
    assert jobs.generate_reminders(conn,dt(2027,1,8,10))["planned"]==0
    assert jobs.generate_reminders(conn,dt(2027,1,9,13,59))["planned"]==0
    assert jobs.generate_reminders(conn,dt(2027,1,9,14))["planned"]==1
    assert jobs.dispatch_pending(conn,dt(2027,1,9,14))["sent"]==1
    assert conn.execute("SELECT recipient_id FROM notifications ORDER BY id DESC LIMIT 1").fetchone()["recipient_id"]=="chenjie"
