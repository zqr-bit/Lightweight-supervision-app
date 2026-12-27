"""会议纪要提取测试：内置示例文本、字段结构、异常输入、接口权限。"""

from __future__ import annotations

import pytest

from conftest import login
from app import config, minutes


def _sample(name: str) -> bytes:
    return (config.SAMPLES_DIR / name).read_bytes()


def test_extract_weekly_sample(conn):
    name = "周度工作例会纪要_2026年第24期.txt"
    cands = minutes.extract_candidates(conn, name, _sample(name))
    assert len(cands) == 6

    required = {"title", "description", "suggested_type_id", "suggested_type_name", "occurred_on",
                "suggested_due_on", "owner_dept_id", "owner_dept_name", "helper_dept_ids",
                "helper_dept_names", "source_excerpt", "source_line", "confidence",
                "type_id", "type_name", "due_on", "helper_names", "excerpt", "source",
                "confidence_label", "page_hint"}
    for c in cands:
        assert required <= set(c)
        assert c["suggested_type_name"] == "周度" and c["suggested_type_id"] == 1
        assert c["type_name"] == c["suggested_type_name"] and c["type_id"] == c["suggested_type_id"]
        assert c["due_on"] == c["suggested_due_on"]
        assert c["helper_names"] == c["helper_dept_names"]
        assert c["excerpt"] == c["source_excerpt"]
        assert c["occurred_on"] == "2026-12-21"
        assert c["confidence"] in ("high", "medium", "low")
        assert c["source_excerpt"].startswith(f"第 {c['source_line']} 行：")
        assert c["description"]
        assert c["owner_dept_id"] or c["due_on"]

    high = {c["title"]: c for c in cands if c["confidence"] == "high"}
    assert "完成晴川一期光伏项目竣工资料归档" in high
    item = high["完成晴川一期光伏项目竣工资料归档"]
    assert item["owner_dept_id"] == 11 and item["owner_dept_name"] == "工程管理部"
    assert item["helper_dept_ids"] == [15] and item["helper_dept_names"] == ["生产技术部"]
    assert item["suggested_due_on"] == "2026-12-30"
    assert item["due_on"] == "2026-12-30" and item["helper_names"] == ["生产技术部"]

    # 无责任部门且无截止日期的综述句被过滤，不进入候选
    assert all(c["owner_dept_id"] or c["due_on"] for c in cands)
    assert not any("上周" in (c["description"] or "") and not c["owner_dept_id"] for c in cands)


def test_extract_monthly_sample(conn):
    name = "月度经营分析会纪要_2026年第9期.txt"
    cands = minutes.extract_candidates(conn, name, _sample(name))
    assert len(cands) == 7
    assert all(c["suggested_type_name"] == "月度" and c["confidence"] == "high" for c in cands)
    assert all(c["occurred_on"] == "2026-12-10" for c in cands)
    assert all(c["owner_dept_id"] is not None and c["suggested_due_on"] for c in cands)
    first = cands[0]
    assert first["title"] == "完成张北储能项目投资收益测算"
    assert first["owner_dept_name"] == "投资发展部" and first["helper_dept_names"] == ["财务资产部"]
    assert first["suggested_due_on"] == "2026-12-31"
    assert first["type_name"] == "月度" and first["due_on"] == "2026-12-31"
    assert first["helper_names"] == ["财务资产部"] and first["excerpt"]


FORMAL_MONTHLY_ISSUE9 = """ - 1  -
金开新能源股份有限公司月度经营分析会
会议纪要
2026年第9期
战略经营部 2026年12月21日
2026年12月21日，公司召开2026年第9次月度经营分析会，部署近
期重点工作，议定事项如下：
一、关于谋划2027年重点工作事项
会议认为，经过一段时期的管理建设，公司经营管理水平显著提升。
（一）业务布局方面，重点抓好算力业务布局、供应链资源拓展、
火电工程建设管理工作。
杨骞副总经理牵头，智算子公司主办。工程方面，算力服务器超节
点化是确定性趋势，为乌兰察布智算中心项目打好基础。
张宇光副总经理牵头，供应链子公司主办。加强算力行业客户资源
拓展，支撑算力主业发展。
张宇光副总经理牵头，火电工作组主办，组织项目建设方案汇报，
科技安质部、采购管理部列席。
2027年1月31日前完成。建立工程周报机制，周度工作例会汇报。
 - 2  -
（二）内部管理方面，重点抓好全流程系统建设，完善生产、交易
管理机制。
数智化工作组主办。推进全流程系统建设，以投管平台为核心。
赵超副总经理牵头，科技安质部主办、电力营销部协办，制定分公
司及运维单位管理评价方案，2027年2月28日前专项汇报；电力营销部
主办，制定交易服务单位评价方案，2027年3月31日前专项汇报。
二、关于强化风电项目前置研判事项
赵超副总经理牵头，科技安质部主办。强化BT项目投决环节前置研
判。2027年1月31日前，方案完成分管领导汇报。
白瓅琨副书记牵头，采购管理部主办。针对风电项目，加强风机采
购后履约管理。2027年1月31日前，方案完成分管领导汇报。
三、关于加强运维单位组件清洗管理工作事项
杨骞副总经理牵头，华南分公司主办。督促运维单位按合同约定完
成清洗作业，跟进效果评估。
四、关于国补应收回款管理事项
杨隽总牵头，财务管理部主办。国补应收回款管理工作由科技安质
部移交至财务管理部。
 - 3  -
（本页无正文）
会议出席人员：
尤明杨、白瓅琨、赵亮
记录：杨琳琳
"""


def test_extract_formal_monthly_issue9(conn):
    cands = minutes.extract_candidates(
        conn, "金开新能源股份有限公司月度经营分析会会议纪要（2026年第9期）.pdf.txt",
        FORMAL_MONTHLY_ISSUE9.encode("utf-8"),
    )
    assert all(c["occurred_on"] == "2026-12-21" for c in cands)
    assert all(c["suggested_type_name"] == "月度" for c in cands)
    blob = " ".join(c["description"] for c in cands)
    assert "本页无正文" not in blob
    assert "会议出席人员" not in blob
    assert not any(c["description"].startswith("1  -") or "会议纪要" in (c["title"] or "") for c in cands)

    owners = [c["owner_dept_name"] for c in cands]
    dues = [c["due_on"] for c in cands]
    assert "智算子公司" in blob and "供应链子公司" in blob and "火电工作组" in blob
    assert "数智化工作组" in blob and "华南分公司" in blob and "财务管理部" in blob
    assert "2027-01-31" in dues and "2027-02-28" in dues and "2027-03-31" in dues
    assert owners.count("电力营销部") == 1
    marketing = next(c for c in cands if c["owner_dept_name"] == "电力营销部")
    assert marketing["due_on"] == "2027-03-31"
    assert "电力营销部主办" in marketing["description"]
    eval_item = next(c for c in cands if "分公司及运维单位管理评价方案" in c["description"])
    assert eval_item["owner_dept_name"] is None
    assert eval_item["helper_dept_names"] == ["电力营销部"]
    assert eval_item["due_on"] == "2027-02-28"
    last = next(c for c in cands if "国补应收回款" in c["description"])
    assert "尤明杨" not in last["description"]
    assert len(cands) == 10


def test_extract_errors_and_empty_results(conn):
    # 不支持的格式
    with pytest.raises(minutes.ExtractError) as ei:
        minutes.extract_candidates(conn, "名单.xlsx", b"abc")
    assert "Excel" in str(ei.value)
    with pytest.raises(minutes.ExtractError) as ei:
        minutes.extract_candidates(conn, "旧版.doc", b"abc")
    assert ".docx" in str(ei.value)

    # 空内容 / 扫描件无文字
    with pytest.raises(minutes.ExtractError):
        minutes.extract_candidates(conn, "空.txt", b"")
    with pytest.raises(minutes.ExtractError):
        minutes.extract_candidates(conn, "空.txt", b"   \n\t ")

    # 损坏的 PDF
    with pytest.raises(minutes.ExtractError):
        minutes.extract_candidates(conn, "坏.pdf", b"not a pdf")

    # 有文字但没有待办事项 → 返回空列表，不报错
    assert minutes.extract_candidates(conn, "闲聊.txt", "今天天气不错，大家辛苦了。".encode("utf-8")) == []


def test_extract_api_flow_and_permissions(client):
    # 上传纪要（仅管理员）
    login(client, "zhangwei")
    content = _sample("月度经营分析会纪要_2026年第9期.txt")
    r = client.post("/api/v1/files", data={"purpose": "minutes"},
                    files={"file": ("月度经营分析会纪要_2026年第9期.txt", content, "text/plain")})
    assert r.status_code == 201
    file_id = r.json()["file_id"]

    r = client.post("/api/v1/minutes/extract", json={"file_id": file_id})
    assert r.status_code == 200
    body = r.json()
    assert body["file_id"] == file_id and len(body["candidates"]) == 7
    assert "人工核对" in body["note"]

    # 参数与文件校验
    r = client.post("/api/v1/minutes/extract", json={})
    assert r.status_code == 422 and r.json()["code"] == "VALIDATION_ERROR"
    r = client.post("/api/v1/minutes/extract", json={"file_id": 99999})
    assert r.status_code == 404 and r.json()["code"] == "FILE_NOT_FOUND"

    # 内容无法解析（损坏 PDF）→ 422 EXTRACT_FAILED
    r = client.post("/api/v1/files", data={"purpose": "minutes"},
                    files={"file": ("扫描件.pdf", b"not a pdf", "application/pdf")})
    assert r.status_code == 201
    r = client.post("/api/v1/minutes/extract", json={"file_id": r.json()["file_id"]})
    assert r.status_code == 422 and r.json()["code"] == "EXTRACT_FAILED"

    # 非管理员不能提取，也不能上传纪要
    login(client, "liqiang")
    r = client.post("/api/v1/minutes/extract", json={"file_id": file_id})
    assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN"
    r = client.post("/api/v1/files", data={"purpose": "minutes"},
                    files={"file": ("纪要.txt", content, "text/plain")})
    assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN"


def test_extract_api_rejects_non_minutes_file(client, conn):
    """proof 用途的文件不能用于纪要提取（返回 404 FILE_NOT_FOUND）。"""
    from conftest import dt
    from app import workflow

    t = workflow.create_task(conn, "zhangwei", {
        "title": "提取校验事项", "description": "", "source": "周例会纪要",
        "occurred_on": "2026-11-01", "due_on": "2026-11-20", "type_id": 1,
        "owner_dept_id": 11, "helper_dept_ids": [],
    }, now=dt(2026, 11, 2), notify=False)
    workflow.apply_action(conn, t["id"], "liqiang", action="assign", version=1, assignee_id="wangfang",
                          now=dt(2026, 11, 2, 10), notify=False)
    proof = workflow.create_file(conn, "wangfang", "证明.txt", b"proof", "proof", task_id=t["id"])

    login(client, "zhangwei")
    r = client.post("/api/v1/minutes/extract", json={"file_id": proof["file_id"]})
    assert r.status_code == 404 and r.json()["code"] == "FILE_NOT_FOUND"


def test_unknown_owner_no_invented_deadline(conn):
    text = "会议时间：2026年12月21日\n星海工作组主办、电力营销部协办，业务方面，项目推进是趋势，完善验收流程。"
    item = minutes.extract_candidates(conn,"月度纪要.txt",text.encode())[0]
    assert item["source_owner"] == "星海工作组" and not item["owner_dept_id"]
    assert item["helper_names"] == ["电力营销部"]
    assert item["title"] == "完善验收流程"
    assert not item["due_on"] and "截止日期待确认" in item["review_hints"]


def test_review_keeps_source_and_separates_helpers(client):
    login(client,"zhangwei")
    source = """会议时间：2026年12月26日
工程管理部主办，生产技术部、财务资产部协办。组织设备验收，安全监察部列席。2027年1月31日前完成。
生产技术部主办。推进设备治理年度专项，2028年2月底前提交报告。"""
    up = client.post("/api/v1/files",data={"purpose":"minutes"},
                     files={"file":("月度分析会纪要.txt",source.encode(),"text/plain")})
    data = {"file_id":up.json()["file_id"]}
    result = client.post("/api/v1/minutes/extract",json=data).json()
    assert result["source_text"] == source
    a,b = result["candidates"]
    assert a["helper_dept_ids"] == [13,15]
    assert a["owner_dept_id"] == 11 and a["due_on"] == "2027-01-31"
    assert b["type_name"] == "年度专项" and b["due_on"] == "2028-02-29"
    client.cookies.clear()
    login(client,"liuyang")
    assert client.post("/api/v1/minutes/extract",json=data).status_code == 403
    assert client.post("/api/v1/tasks",json={**a,"source_file_id":data["file_id"]}).status_code == 422
