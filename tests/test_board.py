import json
from datetime import date
import pytest
from app import board, config, workflow


def login(client, uid):
    assert client.post("/login", data={"userid":uid}, follow_redirects=False).status_code == 302


def test_report_scope(client, conn, demo_db):
    login(client,"wangfang")
    assert 'href="/board"' not in client.get("/").text
    assert client.get("/board").status_code == 403
    login(client,"liqiang")
    assert 'href="/board"' in client.get("/").text
    assert client.get("/board?dept_id=12").status_code == 403
    assert client.get("/board?dept_id=11").status_code == 200
    for uid in ("liuyang","zhangwei"):
        login(client,uid)
        r = client.get("/board?period=all")
        assert r.status_code == 200 and "全公司" in r.text and "部门分类闭环率" in r.text
    conn.execute("INSERT INTO roles VALUES('fengjun','exec',11)")
    conn.execute("INSERT INTO roles VALUES('fengjun','exec',12)")
    login(client,"fengjun")
    assert client.get("/board?dept_id=13").status_code==403
    assert "分管部门" in client.get("/board?dept_id=11").text


def test_board_math(conn, demo_db):
    day = date(2026,11,30)
    access = {"ids":None,"label":"全公司"}
    report = board.report(conn,access,day,None,"all")
    stats = workflow.compute_stats(conn,day)
    assert report["totals"] == stats["totals"]
    assert report["totals"]["tasks"] > 0
    for row in report["departments"]:
        for key in ("tasks","expired","closed","on_time","overdue_open"):
            assert row[key]==sum(c[key] for c in row["cells"].values())
    assert board.report(conn,access,date(2030,1,1),None,"year")["totals"]["tasks"]==0
    with pytest.raises(workflow.AppError):
        board.report(conn,{"ids":[11],"label":"本部门"},day,12,"year")


def test_directory_board_scope(conn, monkeypatch):
    monkeypatch.setattr(config,"MDM_PILOTS",frozenset({"liqiang","wangfang"}))
    for did in ("11","12","13"):
        conn.execute("""INSERT INTO md_units VALUES(?,?,'100000','n',?,'matched',?,'matched')""",
                     (did,"部门"+did, "A" if did=="11" else "C","B" if did!="13" else "C"))
    conn.execute("INSERT INTO md_staff VALUES('A','liqiang','李强','11')")
    conn.execute("INSERT INTO md_staff VALUES('B','wangfang','王芳','11')")
    a = workflow.user_context(conn,"liqiang")
    b = workflow.user_context(conn,"wangfang")
    assert board.scope(conn,a)["ids"]==[11]
    assert board.scope(conn,b)["ids"]==[11,12]
    conn.execute("INSERT INTO app_settings VALUES('board_access_v1',?)",
                 (json.dumps({"leaders":[["B","wangfang","王芳"]]}),))
    assert board.scope(conn,b)["ids"] is None
    assert board.scope(conn,dict(b,name="改名")) is None
    conn.execute("DELETE FROM md_staff WHERE employee_code='B'")
    assert board.scope(conn,b) is None
    assert workflow.user_context(conn,"zhangwei") is None
