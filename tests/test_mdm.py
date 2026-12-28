import httpx
import pytest
from app import config, jobs, mdm, wecom, workflow
from app.timeutil import now_bj

PILOTS = frozenset({"zhangwei", "wangfang"})


def sample():
    org = dict.fromkeys(mdm.ORG.split(), None)
    org.update(organizationCode="100000", parentOrganizationCode="100000", organizationName="试验部",
               existenceStatus="1", isCompany="n", personInChargeCode="03", responsibleLeaderCode="04")
    def person(code, uid, name):
        return dict(employeeCode=code, fullName=name, organizationCode="100000",
                    enterpriseWechatAccount=uid, employeeStatus="在职")
    a = person("01", "zhangwei", "张伟")
    return [org, dict(org, updateAt=123)], [a, person("02", "wangfang", "王芳"),
            person("03", "liqiang", "李强"), person("04", "other", "示例"),
            dict(a, employeeCode="09", employeeStatus="离职")]


def test_bind():
    orgs, people = sample()
    result = mdm.build(orgs, people)
    assert len(result[0]) == 1 and len(result[1]) == 4
    p = mdm.profile(result, "zhangwei")
    assert p["head"] == "李强" and p["executive"] == "示例" and p["employee"] == "01"
    people[2]["employeeStatus"] = "离职"
    p = mdm.profile(mdm.build(orgs, people), "zhangwei")
    assert p["head"] is None and p["head_status"] == "departed"


@pytest.mark.parametrize("issue", ["dept", "loop", "duplicate", "lost", "inactive"])
def test_conflicts(issue):
    orgs, staff = sample()
    if issue == "dept":
        orgs[1]["personInChargeCode"] = "01"
    if issue == "loop":
        orgs.append(dict(orgs[0], organizationCode="9", parentOrganizationCode="9"))
    if issue == "duplicate":
        staff[-1]["employeeStatus"] = "在职"
    if issue == "lost":
        staff[0]["organizationCode"] = "missing"
    if issue == "inactive":
        staff[0]["employeeStatus"] = "离职"
    with pytest.raises(ValueError):
        mdm.profile(mdm.build(orgs, staff), "zhangwei")


def test_projection_and_pagination():
    def handler(request):
        page = int(request.url.params["pageNum"])
        return httpx.Response(200, json={"code":0,"data":{"pageNum":page,"total":2,
                              "dataList":[{"employeeCode":str(page),"mobileNumber":"private"}]}})
    with httpx.Client(transport=httpx.MockTransport(handler), base_url="https://test.local") as client:
        rows = mdm.fetch(client,"MDPersonnel",mdm.EMP,1)
        assert [r["employeeCode"] for r in rows] == ["1","2"]
        assert all("mobileNumber" not in r for r in rows)
        with pytest.raises(ValueError):
            mdm.fetch(client,"MDPersonnel",mdm.EMP,2)


def test_pilot_isolation(client, conn, monkeypatch):
    assert client.post("/login",data={"userid":"liqiang"},follow_redirects=False).status_code==302
    monkeypatch.setattr(config,"MDM_PILOTS",PILOTS)
    assert client.get("/api/v1/me").status_code == 401
    assert client.post("/login",data={"userid":"liqiang"}).status_code == 400
    with pytest.raises(wecom.WecomError):
        wecom.send_text("liqiang","test")
    with pytest.raises(wecom.WecomError):
        wecom.sync_org(conn)
    assert not workflow.enqueue_notification(conn,task_id=None,recipient_id="liqiang",kind="test",
        content="test",link="/",dedup_key="outside",now=now_bj())
    conn.execute("UPDATE users SET active=0 WHERE userid NOT IN ('zhangwei','wangfang')")
    directory=mdm.build(*sample())
    result=mdm.publish(conn,directory,PILOTS)
    assert result["staff"]==4 and result["units"]==1
    assert workflow.user_context(conn,"other") is None
    for uid in PILOTS:
        assert client.post("/login",data={"userid":uid},follow_redirects=False).status_code==302
        me=client.get("/api/v1/me").json()
        assert me["directory"]["head"]=="李强" and me["is_admin"]==(uid=="zhangwei")
        assert "试验部" in client.get("/").text
    directory[1]["01"]=("zhangwei","改名","100000")
    with pytest.raises(ValueError):
        mdm.publish(conn,directory,PILOTS)
    assert conn.execute("SELECT count(*) AS n FROM md_staff").fetchone()["n"] == 4


def test_old_queue(conn, monkeypatch):
    assert workflow.enqueue_notification(conn, task_id=None,recipient_id="liqiang",kind="test",
        content="test",link="/",dedup_key="prior",now=now_bj())
    monkeypatch.setattr(config,"MDM_PILOTS",PILOTS)
    r=jobs.dispatch_pending(conn)
    assert r["sent"]==0 and r["cancelled"]==1


def test_directory_trial(client, conn, monkeypatch):
    from app import trial
    monkeypatch.setattr(config, "MDM_PILOTS", PILOTS)
    conn.execute("UPDATE users SET active=0 WHERE userid NOT IN ('zhangwei','wangfang')")
    orgs, people = sample()
    orgs.append(dict(orgs[0], organizationCode="100001", organizationName="协作部", personInChargeCode="04"))
    people[3]["organizationCode"] = "100001"
    mdm.publish(conn, mdm.build(orgs,people), PILOTS)
    assert client.post("/login",data={"userid":"zhangwei"},follow_redirects=False).status_code==302
    page = client.get("/tasks/new")
    assert page.status_code == 200 and "试验部" in page.text
    depts, heads = trial.catalog(conn)
    assert {m["name"] for m in heads["100000"]["members"]} == {"张伟","王芳"}
    assert heads["100001"]["members"] == []
    item = dict(title="试跑事项",description="核实进度",source="试跑纪要",occurred_on="2026-11-10",
                due_on="2026-11-20",type_id=2,owner_dept_id=100000,helper_dept_ids=[100001],
                heads=[trial.key("03"),trial.key("04")],worker=trial.key("01"))

    def counts():
        return [conn.execute("SELECT count(*) AS n FROM "+t).fetchone()["n"]
                for t in ("users","tasks","notifications","files")]

    def post(**changes):
        return client.post("/api/v1/tasks/trial",json={"items":[dict(item,**changes)]})

    before = counts()
    resp = post()
    assert resp.status_code == 200, resp.text
    assert resp.json()["results"] == [dict(reviewer="李强",worker="张伟",stage="closed",helpers=["示例"],
        actions=["create","assign","report","confirm_progress","submit_close","approve_dept","approve_final"])]
    assert post(worker=trial.key("04")).status_code == 409
    assert post(worker=trial.key("03")).status_code == 409
    assert post(heads=list(reversed(item["heads"]))).status_code == 409
    assert client.post("/api/v1/tasks/batch",json={"items":[item]}).status_code==409
    conn.execute("UPDATE md_staff SET unit_code='100001' WHERE employee_code='01'")
    assert post().status_code == 409
    assert counts() == before
