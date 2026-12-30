"""Simulated identity and delivery only; never contact WeCom."""
import json
from datetime import timedelta

import pytest

from app import config, db, jobs, live, pilot, wecom, workflow as wf
from conftest import login

CREATOR, LEAD, WORKER = "wangfang", "liqiang", "zhangwei"


@pytest.fixture
def env(conn, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "MDM_LIVE", True)
    monkeypatch.setattr(config, "MDM_PILOTS", frozenset())
    f = tmp_path/"pilot.json"
    f.write_text(json.dumps(dict(creator="王芳", lead="李强", worker="张伟")))
    monkeypatch.setattr(pilot, "CONFIG", f)
    conn.execute("""INSERT INTO md_units VALUES ('200009','数字科技部','200000','n','b','matched',NULL,'missing')""")
    for code, uid, name in [('a',CREATOR,'王芳'),('b',LEAD,'李强'),('c',WORKER,'张伟')]:
        conn.execute("INSERT INTO md_staff VALUES (?,?,?,'200009')", (code,uid,name))
    ids = {CREATOR, LEAD, WORKER}
    monkeypatch.setattr(live, "visible_ids", lambda: ids)
    live.refresh(conn, force=True)
    sent=[]
    monkeypatch.setattr(wecom, "send_text", lambda uid, msg, *, deduplicate: sent.append((uid,msg)) if deduplicate else None)
    return ids,sent


def begin(conn):
    return pilot.start(conn,WORKER,CREATOR,LEAD,WORKER)


def test_real_route_isolated(conn, client, env):
    ids,sent=env
    def totals():
        return [conn.execute(f"SELECT COUNT(*) AS n FROM {t}").fetchone()["n"]
                for t in ("tasks","notifications","roles")]
    before=totals()
    login(client,CREATOR)
    assert client.get("/tasks/new").status_code==403
    rid=begin(conn)
    url="/pilot/"+rid
    with pytest.raises(wf.AppError):
        begin(conn)
    assert client.get("/tasks/new").status_code==403
    for actor,verb in [(CREATOR,"creator"),(LEAD,"lead"),(WORKER,"worker")]:
        login(client,actor)
        assert url in client.get("/").text
        page=client.get(url)
        assert page.status_code==200 and pilot.TITLE in page.text
        assert client.post(url,data={"verb":"x"}).status_code==403
        assert client.post(url,data={"verb":verb},follow_redirects=False).status_code==303
        assert client.post(url,data={"verb":verb}).status_code==403
        pilot.deliver(conn)
        assert [u for u,_ in sent]==([LEAD] if actor==CREATOR else [LEAD,WORKER])
    assert all(rid in s and url in s for _,s in sent)
    status=pilot.manage(conn,WORKER)
    assert status["reason"]=="worker_confirmed" and status["after_json"]==status["before_json"]
    login(client,CREATOR)
    assert client.get("/tasks/new").status_code==403
    assert client.get(url).status_code==403
    assert totals()==before


def test_visibility_retry(conn, env, monkeypatch):
    ids,sent=env
    def fail(*args, **kwargs):
        raise wecom.WecomError("offline")
    monkeypatch.setattr(wecom,"send_text",fail)
    rid=begin(conn)
    pilot.action(conn,rid,CREATOR,"creator")
    pilot.deliver(conn)
    assert pilot.current(conn)["attempts"]==1
    ids.remove(LEAD)
    conn.execute("UPDATE pilot_runs SET retry_at=NULL")
    pilot.deliver(conn)
    assert not sent and pilot.manage(conn,WORKER)["reason"]=="identity_block"


def test_stop_timeout(conn, env, monkeypatch):
    ids,sent=env
    with pytest.raises(wf.AppError):
        pilot.start(conn,CREATOR,CREATOR,LEAD,WORKER)
    with pytest.raises(wf.AppError):
        pilot.start(conn,WORKER,LEAD,CREATOR,WORKER)
    rid=begin(conn)
    pilot.action(conn,rid,CREATOR,"creator")
    pilot.manage(conn,WORKER,True)
    pilot.deliver(conn)
    assert not sent
    rid=begin(conn)
    future=pilot.now_bj()+timedelta(hours=3)
    monkeypatch.setattr(pilot,"now_bj",lambda:future)
    assert not pilot.mine(conn,CREATOR)
    with pytest.raises(wf.AppError):
        pilot.action(conn,rid,CREATOR,"creator")
    pilot.deliver(conn)
    assert not pilot.current(conn) and not sent
