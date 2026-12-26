"""第二轮验收。模拟企微和不同用户的独立会话，不发送外部消息。"""
import pytest
from app import workflow as wf, wecom, jobs, signatures
from conftest import dt,login
from test_full_closure import build_task, notes, step, make_task

NOW = dt(2026,11,21,10)


def org(conn):
    depts = [dict(d) for d in conn.execute("SELECT * FROM departments").fetchall()]
    users = [dict(u) for u in conn.execute("SELECT * FROM users WHERE active=1").fetchall()]
    for user in users:
        user["departments"] = [dict(m) for m in conn.execute(
            "SELECT * FROM memberships WHERE userid=?",(user["userid"],)).fetchall()]
    return dict(departments=depts,users=users)


def visit(client, uid):
    client.cookies.clear()
    login(client,uid)


def test_directory_handovers(conn,client,monkeypatch):
    tid = build_task(conn,"working",notify=True)
    visit(client,"wangfang")
    data = org(conn)
    for user in data["users"]:
        if user["userid"] in ("liqiang","wangfang"):
            user["departments"] = [dict(dept_id=12,is_leader=0)]
        if user["userid"] == "chenjie":
            user["departments"][0]["is_leader"] = 1
    monkeypatch.setattr(wecom,"fetch_org",lambda:data)
    assert wecom.sync_org(conn,NOW)["reconciled"] == 1
    assert wecom.sync_org(conn,NOW)["reconciled"] == 0
    task = wf.get_task_row_or_404(conn,tid)
    assert task["reviewer_id"]=="chenjie" and wf.can_transfer_task(task)
    assert client.get(f"/api/v1/tasks/{tid}").status_code==403
    assert client.get("/api/v1/tasks").json()["total"]==0
    with pytest.raises(wf.AppError):
        step(conn,tid,"wangfang","report",NOW,note="旧经办人")
    visit(client,"zhangwei")
    assert task["title"] in client.get("/admin/config?tab=roles").text
    step(conn,tid,"zhangwei","transfer",NOW,assignee_id="zhangqiang")
    step(conn,tid,"zhangqiang","report",NOW,note="交接完成")
    with pytest.raises(wf.AppError):
        step(conn,tid,"liqiang","confirm_progress",NOW)
    assert step(conn,tid,"chenjie","confirm_progress",NOW)["stage"]=="working"


def test_directory_inactive_and_empty(conn,client,monkeypatch):
    tid=build_task(conn,"working")
    visit(client,"wangfang")
    data=org(conn)
    for u in data["users"]:
        if u["userid"]=="wangfang":
            u["active"]=0
    monkeypatch.setattr(wecom,"fetch_org",lambda:data)
    wecom.sync_org(conn,NOW)
    assert client.get("/api/v1/me").status_code in (401,403)
    assert wf.can_transfer_task(wf.get_task_row_or_404(conn,tid))
    data["users"]=[]
    with pytest.raises(wecom.WecomError):
        wecom.sync_org(conn,NOW)
    assert wf.user_context(conn,"zhangwei")["is_admin"]


def test_wecom_multidept_and_root(monkeypatch):
    monkeypatch.setattr(wecom,"_require_configured",lambda:None)
    monkeypatch.setattr(wecom,"get_access_token",lambda *args:"demo")
    def fake(method,path,**kw):
        if "department/list" in path:
            return dict(department=[dict(id=1,parentid=0),dict(id=11,parentid=1),dict(id=12,parentid=1)])
        return dict(userlist=[dict(userid="test",department=[11,12],main_department=11,
                         is_leader_in_dept=[0,1],isleader=1,status=1)])
    monkeypatch.setattr(wecom,"_request_json",fake)
    data=wecom.fetch_org()
    assert data["departments"][0]["parent_id"] is None
    assert data["users"][0]["departments"]==[dict(dept_id=11,is_leader=0),dict(dept_id=12,is_leader=1)]


def test_self_and_missing_admin(conn):
    tid=make_task(conn)["id"]
    with pytest.raises(wf.AppError,match="经办人不能"):
        step(conn,tid,"liqiang","assign",NOW,assignee_id="liqiang")
    tid=build_task(conn,"dept_review")
    with pytest.raises(wf.AppError,match="经办人不能"):
        step(conn,tid,"zhangwei","reassign_reviewer",NOW,reviewer_id="wangfang")
    conn.execute("UPDATE users SET active=0 WHERE userid='zhangwei'")
    with pytest.raises(wf.AppError,match="独立复核"):
        step(conn,tid,"liqiang","approve_dept",NOW)
    assert wf.get_task_row_or_404(conn,tid)["stage"]=="dept_review"


def test_helper_correction_and_missing(conn):
    with pytest.raises(wf.AppError,match="知会"):
        make_task(conn,helper_dept_ids=[10])
    tid=make_task(conn)["id"]
    step(conn,tid,"zhangwei","amend",NOW,notify=True,payload={"helper_dept_ids":[13]})
    jobs.dispatch_pending(conn,now=NOW)
    assert {n["recipient_id"]:n["status"] for n in notes(conn,tid,"helper_notice")}=={"zhaomin":"cancelled","wuqiang":"sent"}


@pytest.mark.parametrize("stage,issuer,approve", [("dept_review","liqiang","approve_dept"),("final_review","zhangwei","approve_final")])
def test_collect_signatures(conn,client,stage,issuer,approve):
    tid=build_task(conn,stage)
    api=f"/api/v1/tasks/{tid}"
    for people in [["wangfang"],["zhaomin"],["fengjun"],["wuqiang","wuqiang"]]:
        with pytest.raises(wf.AppError):
            step(conn,tid,issuer,"countersign" if len(people)>1 else "add_sign",NOW,
                 payload=dict(signer_ids=people),note="核对")
    visit(client,issuer)
    assert "加签 / 会签" in client.get(f"/tasks/{tid}/review").text
    step(conn,tid,issuer,"countersign",NOW,notify=True,payload=dict(signer_ids=["wuqiang","xulei"]),note="核对成本")
    jobs.generate_reminders(conn,NOW)
    jobs.dispatch_pending(conn,NOW)
    assert len([n for n in notes(conn,tid,"sign_todo") if n["status"]=="sent"])==2
    for person in ["wuqiang","xulei"]:
        with pytest.raises(wf.AppError,match="未完成"):
            step(conn,tid,issuer,approve,NOW)
        visit(client,person)
        assert client.get("/").context["items"][0]["my_action"]["action"]=="sign"
        assert "签批同意" in client.get(f"/tasks/{tid}/review").text
        v=wf.get_task_row_or_404(conn,tid)["version"]
        response=client.post(api+"/actions",json=dict(action="sign",version=v,note="同意"))
        assert response.status_code==200,response.text
        assert response.json()["stage"]==stage
        assert client.get(api).status_code==403
        assert client.post(api+"/actions",json=dict(action="sign",version=v+1)).status_code==403
    assert notes(conn,tid,"sign_complete")[-1]["recipient_id"]==issuer
    assert step(conn,tid,issuer,approve,NOW)["stage"]==("closed" if stage=="final_review" else "final_review")
    assert not signatures.participants(conn,tid)


def test_add_sign_reject_and_resubmit(conn):
    tid=build_task(conn,"dept_review")
    step(conn,tid,"liqiang","add_sign",NOW,payload=dict(signer_ids=["wuqiang"]),note="请确认",notify=True)
    assert step(conn,tid,"wuqiang","reject",NOW,note="请补发票",notify=True)["stage"]=="working"
    assert not signatures.participants(conn,tid)
    assert notes(conn,tid,"sign_todo")[0]["status"]=="cancelled"
    assert notes(conn,tid,"rejected")[-1]["recipient_id"]=="wangfang"


def test_admin_extension_then_close(conn,client):
    tid=build_task(conn,"working")
    visit(client,"zhangwei")
    path=f"/api/v1/tasks/{tid}/actions"
    change=dict(action="amend",version=2,due_on="2026-12-20")
    assert client.post(path,json=change).status_code==422
    assert client.post(path,json=dict(change,note="调整验收日期")).status_code==200
    note=wf.list_events(conn,tid)[-1]["note"]
    assert all(v in note for v in ("2026-11-20","2026-12-20","调整验收日期"))
    visit(client,"wangfang")
    fid=client.post("/api/v1/files",data=dict(purpose="proof",task_id=tid),
                    files={"file":("交付.txt",b"proof","text/plain")}).json()["file_id"]
    assert client.post(path,json=dict(action="submit_close",version=3,file_ids=[fid],note="交付")).status_code==200
    visit(client,"liqiang")
    assert client.post(path,json=dict(action="approve_dept",version=4)).status_code==200
    visit(client,"zhangwei")
    assert client.post(path,json=dict(action="approve_final",version=5)).json()["stage"]=="closed"
    assert client.post(path,json=dict(change,version=6,note="再次调整")).status_code==409


def test_same_round_two_open_windows(conn):
    tid = build_task(conn,"final_review")
    start = step(conn,tid,"zhangwei","countersign",NOW,note="共同核对",
                 payload={"signer_ids":["wuqiang","xulei"]})["version"]
    with pytest.raises(wf.AppError,match="签批"):
        wf.set_user_roles(conn,"zhangwei","wuqiang",{"roles":[{"role":"exec"}]})
    with pytest.raises(wf.AppError,match="签批"):
        wf.update_org_settings(conn,"zhangwei",{"strategy_dept_id":10,"exec_dept_id":13})
    step(conn,tid,"wuqiang","sign",NOW)
    with pytest.raises(wf.AppError,match="刷新"):
        wf.apply_action(conn,tid,"xulei",action="sign",version=start-1,now=NOW)
    assert wf.apply_action(conn,tid,"xulei",action="sign",version=start,now=NOW)["version"] == start+2
    assert step(conn,tid,"zhangwei","approve_final",NOW)["stage"] == "closed"


def test_signer_left_and_leader_restored(conn,monkeypatch):
    tid = build_task(conn,"dept_review")
    step(conn,tid,"liqiang","add_sign",NOW,note="确认",notify=True,payload={"signer_ids":["wuqiang"]})
    data = org(conn)
    users = {u["userid"]:u for u in data["users"]}
    users["wuqiang"]["active"] = 0
    monkeypatch.setattr(wecom,"fetch_org",lambda:data)
    wecom.sync_org(conn,NOW)
    assert not signatures.participants(conn,tid)
    assert wf.get_task_row_or_404(conn,tid)["stage"] == "working"
    assert notes(conn,tid,"sign_todo")[0]["status"] == "cancelled"
    lead = next(d for d in users["liqiang"]["departments"] if d["dept_id"] == 11)
    lead["is_leader"] = 0
    wecom.sync_org(conn,NOW)
    assert not wf.get_task_row_or_404(conn,tid)["reviewer_active"]
    lead["is_leader"] = 1
    wecom.sync_org(conn,NOW)
    assert wf.get_task_row_or_404(conn,tid)["reviewer_active"]
    assert wecom.sync_org(conn,NOW)["reconciled"] == 0
