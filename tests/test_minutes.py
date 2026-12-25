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
