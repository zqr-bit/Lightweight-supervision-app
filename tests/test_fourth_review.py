"""9c9777f 第四轮独立复验，模拟组织与收件人。"""
import pytest

from app import config, jobs, minutes, wecom, workflow as wf
from conftest import dt, login
from test_full_closure import build_task, step
from test_org_signing import org
from test_reminders import _notes
from test_review_regressions import ADMIN, ITEM, NOW, WORKER


@pytest.mark.parametrize("words,ids", [
    ("财务资产部协办", [13]), ("协办部门：财务资产部", [13]), ("协办：财务资产部", [13]),
    ("财务资产部 协办", [13]), ("财务资产部　协办", [13]), ("由财务资产部负责协办", [13]),
    ("财务资产部、综合管理部协办", [13,16]), ("财务资产部和综合管理部协办", [13,16]),
    ("财务资产部及电力营销部协办", [12,13]), ("财务资产部配合", [13]), ("无需协办", []),
    ("协办单位: 财务部 与 综合部", [13,16]), ("财务部以及综合管理部共同协办", [13,16]),
    ("协办部门：无", []), ("财务资产部列席，综合管理部参加", []),
])
def test_19_import_edit_and_delivery_agree(conn,client,words,ids):
    login(client,ADMIN)
    text=f"工程管理部主办，{words}。组织设备验收，2027年1月31日前完成。"
    candidate=minutes.extract_text_candidates(conn,"会议.txt","会议时间：2026年12月26日\n"+text)[0]
    assert candidate["owner_dept_id"]==11 and candidate["helper_dept_ids"]==ids
    if words.startswith("协办"):
        assert candidate["title"]=="组织设备验收"
    check=client.post("/api/v1/minutes/check-helpers",json={"description":text}).json()
    assert check["matched_helpers"]==ids and check["unmatched_helpers"]==[]
    if ids:
        with pytest.raises(wf.AppError) as e:
            wf.create_task(conn,ADMIN,dict(ITEM,description=text,helper_dept_ids=ids[1:]))
        assert e.value.code=="HELPER_MISMATCH" and not _notes(conn)
    tid=wf.create_task(conn,ADMIN,candidate)["id"]
    jobs.dispatch_pending(conn)
    expected={12:"zhaomin",13:"wuqiang",16:"hanbing"}
    sent=[n["recipient_id"] for n in _notes(conn,tid) if n["kind"]=="helper_notice" and n["status"]=="sent"]
    assert sorted(wf.get_helper_dept_ids(conn,tid))==ids
    assert sorted(sent)==sorted(expected[i] for i in ids)


@pytest.mark.parametrize("words", ["星海工作组协办","协办部门：星海工作组","协办部门：待定","协办：",
    "由相关单位协办","外单位财务资产部协办","协办部门：财务部和星海工作组","工程管理部协办"])
def test_19_ambiguous_requires_review_before_dispatch(conn,words):
    text=f"工程管理部主办，{words}。完成验收，2027年1月31日前完成。"
    item=minutes.extract_text_candidates(conn,"会议.txt","会议时间：2026年12月26日\n"+text)[0]
    assert item["unmatched_helpers"]
    item.pop("unmatched_helpers")
    with pytest.raises(wf.AppError) as e:
        wf.create_tasks_batch(conn,ADMIN,[ITEM,item])
    assert e.value.code=="HELPER_UNRESOLVED" and not _notes(conn)
    assert not conn.execute("SELECT id FROM tasks").fetchone()
    decision="selected" if item["helper_dept_ids"] else "skip"
    tid=wf.create_task(conn,ADMIN,dict(item,helper_decision=decision))["id"]
    assert "人工核对" in wf.list_events(conn,tid)[0]["note"]
    assert [n["recipient_id"] for n in _notes(conn,tid) if n["kind"]=="helper_notice"]==(
        ["wuqiang"] if decision=="selected" else [])


@pytest.mark.parametrize("stage,rid,kind", [("pending_assign","liqiang","assign_todo"),("working",WORKER,"assigned")])
@pytest.mark.parametrize("retry",[False,True])
def test_23_one_current_assignment_even_after_retry(conn,stage,rid,kind,retry):
    tid=build_task(conn,stage,notify=True)
    if retry:
        conn.execute("UPDATE notifications SET status='failed',attempts=1,next_try_at=? WHERE kind=?",
                     (dt(2026,11,21,11).isoformat(),kind))
    for title in ["乙项目","丙项目"]:
        step(conn,tid,ADMIN,"amend",NOW,payload=dict(title=title),notify=True)
    jobs.dispatch_pending(conn,NOW)
    if retry:
        assert not [n for n in _notes(conn,tid) if n["status"]=="sent" and n["recipient_id"]==rid]
    jobs.dispatch_pending(conn,dt(2026,11,21,12))
    sent=[n for n in _notes(conn,tid) if n["status"]=="sent"]
    assert all("丙项目" in n["content"] for n in sent)
    mine=[n for n in sent if n["recipient_id"]==rid]
    assert len(mine)==1 and mine[0]["kind"]==kind and "更正" in mine[0]["content"]
    assert mine[0]["link"].endswith(f"/tasks/{tid}"+("/fill?mode=progress" if rid==WORKER else ""))
    assert sum(n["recipient_id"]=="liqiang" for n in sent)==1
    assert jobs.dispatch_pending(conn,dt(2026,11,21,13))["sent"]==0


def test_23_preserve_sent_and_refresh_silent_amend(conn):
    tid=build_task(conn,"pending_assign",notify=True,helper_dept_ids=[])
    jobs.dispatch_pending(conn,NOW)
    original=_notes(conn,tid)[0]
    step(conn,tid,"liqiang","assign",NOW,assignee_id=WORKER,notify=True)
    step(conn,tid,ADMIN,"amend",NOW,payload=dict(title="最新项目"),notify=False)
    jobs.dispatch_pending(conn,NOW)
    assert _notes(conn,tid)[0]==original
    sent=[n for n in _notes(conn,tid) if n["status"]=="sent" and n["recipient_id"]==WORKER]
    assert len(sent)==1 and "最新项目" in sent[0]["content"]


def test_sync_rejects_missing_last_admin_but_allows_bootstrap(conn,monkeypatch):
    data=org(conn)
    data["users"]=[u for u in data["users"] if u["userid"]!=ADMIN]
    monkeypatch.setattr(wecom,"fetch_org",lambda:data)
    with pytest.raises(wecom.WecomError,match="管理员"):
        wecom.sync_org(conn,NOW)
    assert wf.list_active_admins(conn)==[ADMIN]
    assert "blocked" in jobs.run_reminders(NOW)
    data.update(org(conn))
    assert wecom.sync_org(conn,NOW)["active_admins"]==1
    assert "blocked" not in jobs.run_reminders(NOW)
    conn.execute("DELETE FROM roles WHERE role='admin'")
    assert wecom.sync_org(conn,NOW)["active_admins"]==0


def test_explicitly_disabled_admin_is_never_reactivated(conn,monkeypatch):
    data=org(conn)
    next(u for u in data["users"] if u["userid"]==ADMIN)["active"]=0
    monkeypatch.setattr(wecom,"fetch_org",lambda:data)
    assert wecom.sync_org(conn,NOW)["active_admins"]==0
    assert not wf.user_context(conn,ADMIN)
    monkeypatch.setattr(config,"DEV_MODE",False)
    assert "blocked" in jobs.run_reminders(NOW)


def test_mixed_helper_names_require_only_one_manual_mapping(conn):
    text = "工程管理部主办，协办部门：财务资产部和星海工作组。"
    item = dict(ITEM,description=text,helper_dept_ids=[13,12])
    with pytest.raises(wf.AppError) as err:
        wf.create_task(conn,ADMIN,item)
    assert err.value.code=="HELPER_UNRESOLVED"
    tid=wf.create_task(conn,ADMIN,dict(item,helper_decision="selected"))["id"]
    assert sorted(wf.get_helper_dept_ids(conn,tid))==[12,13]
    with pytest.raises(wf.AppError) as err:
        wf.create_task(conn,ADMIN,dict(item,helper_dept_ids=[12],helper_decision="selected"))
    assert err.value.code=="HELPER_MISMATCH"


def test_23_amend_after_delivery_only_sends_one_new_correction(conn):
    tid=build_task(conn,"working",notify=True,helper_dept_ids=[])
    jobs.dispatch_pending(conn,NOW)
    initial=_notes(conn,tid)
    step(conn,tid,ADMIN,"amend",NOW,payload=dict(title="最新项目"),notify=True)
    jobs.dispatch_pending(conn,NOW)
    assert _notes(conn,tid)[:len(initial)]==initial
    sent=[n for n in _notes(conn,tid)[len(initial):] if n["status"]=="sent"]
    assert sorted(n["recipient_id"] for n in sent)==["liqiang",WORKER]
    assert all("最新项目" in n["content"] for n in sent)
