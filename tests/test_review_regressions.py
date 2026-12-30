"""Regression cases from the 0a2c8e2 independent review. No real WeCom delivery."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest
from app import db, drafts, jobs, minutes, workflow as wf
from app.main import _config_transfers
from conftest import dt, login
from test_full_closure import build_task, notes, step, upload_proof
from test_reminders import _task

ADMIN = "zhangwei"
WORKER = "wangfang"
NOW = dt(2026,11,21,10)
ITEM = dict(title="设备验收",source="审查",occurred_on="2026-11-03",due_on="2026-11-20",
            owner_dept_id=11,type_id=1,helper_dept_ids=[12])


@pytest.mark.parametrize("stage", ["progress_review","dept_review","final_review"])
def test_review_cannot_swap_proof(conn, stage):
    tid = build_task(conn,stage)
    before = wf.get_task_row_or_404(conn,tid)
    for payload in [dict(title="付款"),dict(description="新要求"),dict(assignee_id="chenjie"),
                    dict(type_id=1),dict(helper_dept_ids=[]),dict(title="付款",assignee_id="chenjie")]:
        with pytest.raises(wf.AppError) as e:
            step(conn,tid,ADMIN,"amend",NOW,payload=payload)
        assert e.value.status_code == 409
    assert wf.get_task_row_or_404(conn,tid) == before
    assert step(conn,tid,ADMIN,"amend",NOW,payload={"due_on":"2026-11-28"},note="延期")["stage"] == stage
    reviewer = ADMIN if stage=="final_review" else "liqiang"
    step(conn,tid,reviewer,"reject",NOW,note="更换责任人")
    step(conn,tid,ADMIN,"amend",NOW,payload=dict(title="付款",assignee_id="chenjie"))
    assert "闭环测试事项" in wf.list_events(conn,tid)[-1]["note"]
    with pytest.raises(wf.AppError):
        step(conn,tid,ADMIN,"approve_final",NOW)
    fid = upload_proof(conn,tid,"chenjie")
    step(conn,tid,"chenjie","submit_close",NOW,note="重新申请",file_ids=[fid])
    step(conn,tid,"liqiang","approve_dept",NOW)
    assert step(conn,tid,ADMIN,"approve_final",NOW)["stage"] == "closed"


def test_concurrent_dispatch_replays_once(conn):
    def dispatch(_):
        c = db.get_conn()
        try:
            return wf.create_tasks_batch(c,ADMIN,[ITEM,ITEM],request_id="receipt-1")
        finally:
            c.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first,retry = pool.map(dispatch,range(2))
    assert first == retry and first["count"] == 2
    assert conn.execute("SELECT COUNT(*) AS n FROM notifications").fetchone()["n"] == 4
    with pytest.raises(wf.AppError) as exc:
        wf.create_tasks_batch(conn,ADMIN,[ITEM],request_id="receipt-1")
    assert exc.value.code == "BATCH_CONFLICT"
    single = wf.create_task(conn,ADMIN,ITEM,request_id="receipt-2")
    assert single == wf.create_task(conn,ADMIN,ITEM,request_id="receipt-2")
    assert conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"] == 3


def test_missing_worker_and_recovery(conn):
    tid = build_task(conn,"pending_assign")
    conn.execute("UPDATE users SET active=0 WHERE userid IN (SELECT userid FROM memberships WHERE dept_id=11 AND is_leader=0)")
    admin = wf.user_context(conn,ADMIN)
    assert _config_transfers(conn,admin)[0]["no_candidates"]
    with pytest.raises(wf.AppError) as exc:
        wf.create_task(conn,ADMIN,ITEM)
    assert exc.value.code == "NO_ASSIGNEE"
    conn.execute("UPDATE users SET active=1 WHERE userid=?",(WORKER,))
    assert not _config_transfers(conn,admin)
    assert step(conn,tid,"liqiang","assign",NOW,assignee_id=WORKER)["stage"] == "working"


def test_helper_decision_is_auditable(conn):
    raw = "会议时间：2026年12月26日\n工程管理部主办，星海工作组协办。组织设备验收，2027年1月31日前完成。"
    file = wf.create_file(conn,ADMIN,"会议.txt",raw.encode(),"minutes")
    candidate = minutes.extract_text_candidates(conn,"会议.txt",raw)[0]
    assert candidate["unmatched_helpers"] == ["星海工作组"]
    candidate["source_file_id"] = file["file_id"]
    candidate.pop("unmatched_helpers")
    with pytest.raises(wf.AppError) as e:
        wf.create_task(conn,ADMIN,candidate)
    assert e.value.code == "HELPER_UNRESOLVED"
    skip = wf.create_task(conn,ADMIN,dict(candidate,helper_decision="skip"))
    assert "无需知会" in wf.list_events(conn,skip["id"])[0]["note"]
    assert not notes(conn,skip["id"],"helper_notice")
    sent = wf.create_task(conn,ADMIN,dict(candidate,helper_decision="selected",helper_dept_ids=[12]))
    assert len(notes(conn,sent["id"],"helper_notice")) == 1


def test_history_before_extension_owner_change_and_cancel(conn):
    closed = build_task(conn,"closed")
    tid = build_task(conn,"pending_assign",helper_dept_ids=[])
    previous = wf.compute_stats(conn,"2026-11-30")["totals"]
    assert previous["close_rate"] == 50 and previous["overdue_open"] == 1
    step(conn,tid,ADMIN,"amend",dt(2026,12,5),payload=dict(due_on="2026-12-31",owner_dept_id=12),note="延期")
    step(conn,tid,ADMIN,"cancel",dt(2026,12,6),note="作废")
    assert wf.compute_stats(conn,"2026-11-30")["totals"] == previous
    admin = wf.user_context(conn,ADMIN)
    items = wf.list_tasks(conn,admin,dept_id=11,bucket="due",as_of="2026-11-30")
    assert items["total"] == 2 and {i["id"] for i in items["items"]} == {tid,closed}
    assert all(i["due_on"]=="2026-11-20" for i in items["items"])
    assert wf.compute_stats(conn,"2026-12-05",dept_id=12)["totals"]["not_due"] == 1
    assert wf.compute_stats(conn,"2026-12-06")["totals"]["tasks"] == 1


def test_annual_rename_inbox_and_queue(conn):
    tid = _task(conn,type_id=3,due="2027-12-31",created=(2027,1,1,9,0))
    step(conn,tid,WORKER,"report",dt(2027,1,3),note="一月")
    step(conn,tid,"liqiang","confirm_progress",dt(2027,1,4))
    wf.update_task_type(conn,ADMIN,3,dict(name="年度重点任务",reminder_json={"period":"monthly","day":5}))
    who = wf.user_context(conn,WORKER)
    jan = wf.home_data(conn,who,today=date(2027,1,5))
    assert not jan["todo"] and jan["related"][0]["month_done"]
    assert "submit_close" in jan["related"][0]["allowed_actions"]
    assert jobs.generate_reminders(conn,dt(2027,1,5,10))["planned"] == 0
    assert wf.home_data(conn,who,today=date(2027,2,1))["todo"][0]["id"] == tid
    assert jobs.generate_reminders(conn,dt(2027,2,5,10))["planned"] == 2
    assert jobs.generate_reminders(conn,dt(2027,2,8,10))["planned"] == 0
    result = jobs.dispatch_pending(conn,dt(2027,2,8,11))
    assert result["sent"] == 2 and result["cancelled"] == 0
    assert jobs.generate_reminders(conn,dt(2027,2,11,10))["planned"] == 0
    assert jobs.generate_reminders(conn,dt(2027,2,11,11))["planned"] == 2
    candidate = minutes.extract_text_candidates(conn,"会议.txt","工程管理部主办。推进设备治理年度专项，2028年2月底前提交报告。")[0]
    assert candidate["type_id"] == 3 and candidate["type_name"] == "年度重点任务"


def test_regular_stale_after_report(conn):
    tid = _task(conn)
    assert jobs.generate_reminders(conn,dt(2026,11,9,9))["planned"] == 2
    step(conn,tid,WORKER,"report",dt(2026,11,9,10),notify=True,note="进度")
    assert jobs.dispatch_pending(conn,dt(2026,11,9,11))["sent"] == 1
    assert all(n["status"] == "cancelled" for n in notes(conn,tid,"remind_regular"))


def test_draft_proof_survives_due_date_conflict(conn,client):
    tid = build_task(conn,"working")
    fid = upload_proof(conn,tid,WORKER)
    login(client,WORKER)
    key = f"fill-{tid}-close"
    data = dict(revision="a"*32,note="完成说明",version=2,uploaded=[{"file_id":fid}])
    assert client.post("/api/v1/drafts/"+key,json=dict(userid=WORKER,body=data)).status_code == 200
    step(conn,tid,ADMIN,"amend",NOW,payload=dict(due_on="2026-12-10"),note="延期")
    payload = dict(action="submit_close",note="完成说明",version=2,file_ids=[fid])
    url = f"/api/v1/tasks/{tid}/actions"
    assert client.post(url,json=payload).json()["code"] == "VERSION_CONFLICT"
    assert client.get(f"/tasks/{tid}/fill?mode=close").context["draft"] == data
    assert not drafts.load(conn,"chenjie",key)
    assert client.post(url,json=dict(payload,version=3,draft_revision=data["revision"])).status_code == 200
    assert not drafts.load(conn,WORKER,key)
    assert conn.execute("SELECT COUNT(*) AS n FROM event_files").fetchone()["n"] == 1


def test_persist_only_remaining_and_receipt(conn,client):
    login(client,ADMIN)
    body = dict(revision="b"*32,pending="batch-test",
                items=[dict(ITEM,enabled=i<7,title=str(i)) for i in range(10)])
    draft = dict(userid=ADMIN,body=body)
    assert client.post("/api/v1/drafts/new",json=draft).status_code == 200
    payload = dict(request_id="batch-test",items=body["items"][:7])
    first = client.post("/api/v1/tasks/batch",json=payload)
    assert first.status_code == 201
    assert client.post("/api/v1/tasks/batch",json=payload).json() == first.json()
    restored = client.get("/tasks/new").context["draft"]
    assert len(restored["receipt"]) == 7 and [i["title"] for i in restored["items"]] == ["7","8","9"]
    assert not drafts.load(conn,"liuyang","new")
    assert client.post("/api/v1/drafts/new",json=draft).status_code == 409
    assert client.post("/api/v1/tasks/batch",json=dict(request_id="second",items=restored["items"])).status_code == 201
    assert conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"] == 10


def test_legacy_review_blocks_changed_issue_and_allows_due_only(conn):
    tid = build_task(conn,"final_review")
    step(conn,tid,ADMIN,"amend",NOW,payload=dict(due_on="2026-11-30"),note="延期、补充检查")
    assert step(conn,tid,ADMIN,"approve_final",NOW)["stage"] == "closed"
    tid = build_task(conn,"final_review")
    wf._insert_event(conn,tid,"amend",ADMIN,"更正：标题","final_review","final_review",NOW)
    with pytest.raises(wf.AppError) as exc:
        step(conn,tid,ADMIN,"approve_final",NOW)
    assert exc.value.code == "REVIEW_CHANGED"


def test_annual_return_reopens_reminder_and_legacy_config(conn):
    tid = _task(conn,type_id=3,due="2027-12-31",created=(2027,1,1,9,0))
    conn.execute("DELETE FROM app_settings WHERE key='annual_policy_v1'")
    conn.execute("UPDATE task_types SET reminder_json=? WHERE id=3", ('{"period":"monthly","day":5}',))
    db.init_db()
    db.init_db()
    assert wf.is_annual(wf.get_task_row_or_404(conn,tid))
    assert jobs.generate_reminders(conn,dt(2027,1,5,9))["planned"] == 2
    assert jobs.dispatch_pending(conn,dt(2027,1,5,10))["sent"] == 2
    step(conn,tid,WORKER,"report",dt(2027,1,5,11),note="初稿")
    step(conn,tid,"liqiang","reject",dt(2027,1,5,13),note="补报")
    assert jobs.generate_reminders(conn,dt(2027,1,6,9))["planned"] == 2
    assert jobs.generate_reminders(conn,dt(2027,1,6,10))["planned"] == 0


def test_no_substitution_after_countersign(conn):
    tid = build_task(conn,"final_review")
    step(conn,tid,ADMIN,"countersign",NOW,payload=dict(signer_ids=["wuqiang","xulei"]),note="共同审核")
    for uid in ("wuqiang","xulei"):
        step(conn,tid,uid,"sign",NOW,note="同意")
    with pytest.raises(wf.AppError) as exc:
        step(conn,tid,ADMIN,"amend",NOW,payload=dict(title="换项目",assignee_id="chenjie"))
    assert exc.value.code == "SIGN_ACTIVE"
    step(conn,tid,ADMIN,"amend",NOW,payload=dict(due_on="2026-12-15"),note="改期")
    assert step(conn,tid,ADMIN,"approve_final",NOW)["stage"] == "closed"


def test_previous_months_late_confirmation_does_not_skip_current_period(conn):
    tid = _task(conn,type_id=3,due="2027-12-31",created=(2027,1,1,9,0))
    step(conn,tid,WORKER,"report",dt(2027,1,31),note="一月")
    step(conn,tid,"liqiang","confirm_progress",dt(2027,2,1))
    assert jobs.generate_reminders(conn,dt(2027,2,5,10))["planned"] == 2
    assert wf.home_data(conn,wf.user_context(conn,WORKER),today=date(2027,2,5))["todo"][0]["id"]==tid
