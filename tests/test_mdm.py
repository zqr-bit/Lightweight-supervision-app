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
    orgs,people=sample()
    orgs.append(dict(orgs[0],organizationCode="100002"))
    for person in people:
        person["organizationCode"]="100002"
    directory=mdm.build(orgs,people)
    result=mdm.publish(conn,directory,PILOTS)
    assert result["staff"]==4 and result["units"]==2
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
    orgs.append(dict(orgs[0], organizationCode="100002"))
    for person in people:
        person["organizationCode"] = "100002"
    orgs.append(dict(orgs[0], organizationCode="100001", organizationName="协作部", personInChargeCode="04"))
    people[3]["organizationCode"] = "100001"
    mdm.publish(conn, mdm.build(orgs,people), PILOTS)
    assert client.post("/login",data={"userid":"zhangwei"},follow_redirects=False).status_code==302
    page = client.get("/tasks/new")
    assert page.status_code == 200 and "试验部" in page.text
    depts, heads = trial.catalog(conn)
    assert {m["name"] for m in heads["100002"]["members"]} == {"张伟","王芳"}
    assert heads["100001"]["members"] == []
    item = dict(title="试跑事项",description="核实进度",source="试跑纪要",occurred_on="2026-11-10",
                due_on="2026-11-20",type_id=2,owner_dept_id=100002,helper_dept_ids=[100001],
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


def pair_sample(left=200, right=100):
    orgs, people = sample()
    def unit(code, parent, label, **kw):
        return dict(orgs[0],organizationCode=code,parentOrganizationCode=parent,
                    organizationName=label,**kw)
    orgs = [dict(orgs[0],isCompany="y"),unit("200000","100000","技术",isCompany="y"),
            unit("100001","100000","党委组织部（人力资源部）",updateAt=left),
            unit("200001","200000","人力资源部",updateAt=right,personInChargeCode="04",responsibleLeaderCode="03"),
            unit("300001","100000","其他部门")]
    for p in people:
        p["organizationCode"]="100001" if p["employeeCode"] in ("01","03") else "200001"
    return orgs,people


@pytest.mark.parametrize("a,b",[(101,101),(None,100),("invalid",100),(100,0)])
def test_pending_pair(a,b):
    orgs,people=pair_sample(a,b)
    orgs[3]["responsibleLeaderCode"]="04"
    p=mdm.profile(mdm.build(orgs,people),"zhangwei")
    assert p["head_status"]=="review" and not p["head"]
    assert p["executive"]=="示例"


def test_weekly_pair_changes(conn,client,monkeypatch):
    from app import board,trial
    monkeypatch.setattr(config,"MDM_PILOTS",PILOTS)
    conn.execute("UPDATE users SET active=0 WHERE userid NOT IN ('zhangwei','wangfang')")
    orgs,people=pair_sample()
    orgs[2]["responsibleLeaderCode"]="02"
    def sync():
        result=mdm.publish(conn,mdm.build(orgs,people),PILOTS)
        assert result["staff"]==4 and result["merged"]==1
        return result
    sync()
    assert client.post("/login",data={"userid":"zhangwei"},follow_redirects=False).status_code==302
    assert "中台合并" in client.get("/admin/config?tab=roles").text
    assert workflow.user_context(conn,"zhangwei")["directory"]["head"]=="李强"
    def access():
        return board.scope(conn,workflow.user_context(conn,"wangfang"))
    assert access()["ids"]==[200001]
    d,r=trial.catalog(conn)
    assert {x["dept_id"] for x in d}=={200001}
    assert {s["name"] for s in r["200001"]["members"]}=={"张伟","王芳","示例"}
    orgs[3]["updateAt"]=300
    people[0]["organizationCode"]="300001"
    sync()
    assert access() is None
    assert trial.catalog(conn)[1]["200001"]["name"]=="示例"
    assert {s["name"] for s in trial.catalog(conn)[1]["200001"]["members"]}=={"王芳","李强"}
    orgs[2]["updateAt"]=300
    assert sync()["pending_review"]==1
    assert trial.catalog(conn)[1]["200001"] is None
    assert access() is None
    assert "待核对" in client.get("/admin/config?tab=roles").text
    assert conn.execute("SELECT count(*) AS n FROM md_units").fetchone()["n"]==5
    assert conn.execute("SELECT count(*) AS n FROM notifications").fetchone()["n"]==0


def test_inactive_and_ambiguous_pairs():
    orgs,people=pair_sample()
    people[2]["employeeStatus"]="离职"
    assert mdm.profile(mdm.build(orgs,people),"wangfang")["head_status"]=="departed"
    orgs.append(dict(orgs[2],organizationCode="100002"))
    assert not mdm.build(orgs,people)[0].pairs
    orgs[-1]["existenceStatus"]="4"
    assert len(mdm.build(orgs,people)[0].pairs)==1


def test_branch_as_department(conn,monkeypatch):
    from app import board,trial
    from app.management import DIRECTORY
    orgs,people=pair_sample()
    for unit in orgs[2:4]:
        unit["organizationName"]="北区分公司"
    orgs[4].update(organizationCode="11",parentOrganizationCode="100001",organizationName="北区分综合部",personInChargeCode="02")
    orgs.append(dict(orgs[4],organizationCode="12",parentOrganizationCode="11",organizationName="管理组"))
    orgs.append(dict(orgs[4],organizationCode="13",parentOrganizationCode="200001",organizationName="运营部"))
    orgs.append(dict(orgs[4],organizationCode="14",parentOrganizationCode="200000",organizationName="西区分公司筹备组"))
    orgs.append(dict(orgs[4],organizationCode="15",parentOrganizationCode="14",organizationName="西区分综合部"))
    orgs.append(dict(orgs[4],organizationCode="16",parentOrganizationCode="12",organizationName="独立单位",isCompany="y"))
    orgs.append(dict(orgs[4],organizationCode="17",parentOrganizationCode="16",organizationName="独立单位综合部",personInChargeCode="03"))
    people[0]["organizationCode"]="12"
    people[1]["organizationCode"]="13"
    orgs[5]["personInChargeCode"]="03"
    for u in orgs[7:]:
        u["personInChargeCode"]="03"
    for i in (11,12):
        workflow.create_task(conn,"zhangwei",dict(title="历史",source="例会",type_id=2,
             occurred_on="2026-11-10",due_on="2026-11-20",owner_dept_id=i),notify=False)
    monkeypatch.setattr(config,"MDM_PILOTS",PILOTS)
    conn.execute("UPDATE users SET active=0 WHERE userid NOT IN ('zhangwei','wangfang')")
    directory=mdm.build(orgs,people)
    assert mdm.profile(directory,"zhangwei")["department"]=="北区分公司"
    mdm.publish(conn,directory,PILOTS)
    depts,heads=trial.catalog(conn)
    assert {d["dept_id"] for d in depts}=={200001}
    assert heads["200001"]["name"]=="李强"
    assert {m["name"] for m in heads["200001"]["members"]}=={"张伟","王芳","示例"}
    u=workflow.user_context(conn,"wangfang")
    assert u["directory"]["department"]=="北区分公司" and board.scope(conn,u) is None
    assert conn.execute(DIRECTORY+"SELECT target FROM org_routes WHERE code='15'").fetchone()["target"]=="14"
    report=workflow.compute_stats(conn,"2026-12-01",restrict_dept_ids=[200001],matrix=True)
    assert [(d["name"],d["tasks"]) for d in report["by_dept"]]==[("北区分公司",2)]
    assert not workflow.compute_stats(conn,"2026-12-01",restrict_dept_ids=[11])["by_dept"]
    item=dict(title="分公司验证",source="周会",type_id=2,occurred_on="2026-11-10",due_on="2026-11-20",
              owner_dept_id=200001,worker=trial.key("02"),heads=[trial.key("03")])
    assert trial.run(conn,[item])["results"][0]["stage"]=="closed"
    people[1]["organizationCode"]="15"
    mdm.publish(conn,mdm.build(orgs,people),PILOTS)
    with pytest.raises(workflow.AppError):
        trial.run(conn,[item])
    assert workflow.user_context(conn,"wangfang")["directory"]["department"]=="西区分公司筹备组"


def test_project_boundaries(conn, monkeypatch):
    from app import board,trial
    from app.management import DIRECTORY
    orgs,people=pair_sample()
    for code,parent,name,kind in [
            ("600300","200000","示例供应链有限公司","y"),
            ("88","600300","供应链运营部","n"),
            ("89","600300","光伏项目公司","n"),
            ("90","89","工程部","n"),
            ("91","100001","项目法人","y"),
            ("92","91","分公司","n"),
            ("93","200000","电力有限公司","n")]:
        orgs.append(dict(orgs[0],organizationCode=code,parentOrganizationCode=parent,
                         organizationName=name,isCompany=kind,personInChargeCode="03"))
        people.append(dict(people[0],employeeCode=code,enterpriseWechatAccount="test"+code,fullName=name+"成员",organizationCode=code))
    monkeypatch.setattr(config,"MDM_PILOTS",PILOTS)
    conn.execute("UPDATE users SET active=0 WHERE userid NOT IN ('zhangwei','wangfang')")
    mdm.publish(conn,mdm.build(orgs,people),PILOTS)
    depts,heads=trial.catalog(conn)
    assert {d["dept_id"] for d in depts}=={200001,600300}
    assert len(heads["600300"]["members"])==2
    assert len(heads["200001"]["members"])==3
    assert conn.execute(DIRECTORY+"SELECT count(*) AS n FROM org_staff").fetchone()["n"]==6
    assert conn.execute("SELECT count(*) AS n FROM md_staff").fetchone()["n"]==11
    assert board.scope(conn,workflow.user_context(conn,"wangfang")) is None

def test_finance_sections_and_excluded_units(conn, monkeypatch):
    from app import trial
    orgs,people=pair_sample()
    for code,parent in [("200005","200000"),("200067","200005"),("200074","200000"),("200077","200000")]:
        orgs.append(dict(orgs[2],organizationCode=code,parentOrganizationCode=parent,
                         organizationName="测试"+code,personInChargeCode="03"))
        people.append(dict(people[0],employeeCode=code,enterpriseWechatAccount="test"+code,
                           fullName="成员"+code,organizationCode=code))
    people[2]["organizationCode"]="200005"
    monkeypatch.setattr(config,"MDM_PILOTS",PILOTS)
    conn.execute("UPDATE users SET active=0 WHERE userid NOT IN ('zhangwei','wangfang')")
    mdm.publish(conn,mdm.build(orgs,people),PILOTS)
    depts,heads=trial.catalog(conn)
    assert {d["dept_id"] for d in depts}=={200001,200005}
    assert heads["200005"]["sections"]=={"本部":2,"财务共享中心":1}
    assert {m["name"]:m["section"] for m in heads["200005"]["members"]}=={
        "成员200005":"本部","成员200067":"财务共享中心"}
