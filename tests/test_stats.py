"""统计口径测试：分母、闭环、按时、超期、按部门归属（协办不重复计数）、as_of 回看、分母为零、权限。"""

from __future__ import annotations

from datetime import date

from conftest import dt, err, login
from app import workflow

import pytest

OWNER_REVIEWER = {11: ("liqiang", "wangfang"), 12: ("zhaomin", "sunhao")}


def _new(conn, title, due, *, owner=11, type_id=2, helpers=(), occurred="2026-11-01"):
    return workflow.create_task(conn, "zhangwei", {
        "title": title, "description": "", "source": "月度经营分析会纪要",
        "occurred_on": occurred, "due_on": due, "type_id": type_id,
        "owner_dept_id": owner, "helper_dept_ids": list(helpers),
    }, now=dt(2026, 11, 2, 9, 0), notify=False)


def _assign(conn, tid, owner=11):
    reviewer, assignee = OWNER_REVIEWER[owner]
    return workflow.apply_action(conn, tid, reviewer, action="assign", version=1,
                                 assignee_id=assignee, now=dt(2026, 11, 3, 9, 0), notify=False)["version"]


def _closed_task(conn, title, due, closed_on, *, owner=11, type_id=2, helpers=()):
    """建单并在 closed_on 当天复核销号（前置步骤都在 11-03 ~ 11-07 完成）。"""
    reviewer, assignee = OWNER_REVIEWER[owner]
    t = _new(conn, title, due, owner=owner, type_id=type_id, helpers=helpers)
    tid = t["id"]
    v = _assign(conn, tid, owner)
    v = workflow.apply_action(conn, tid, assignee, action="report", version=v, note="推进中",
                              now=dt(2026, 11, 4, 10, 0), notify=False)["version"]
    v = workflow.apply_action(conn, tid, reviewer, action="confirm_progress", version=v,
                              now=dt(2026, 11, 5, 10, 0), notify=False)["version"]
    f = workflow.create_file(conn, assignee, f"{title}-验收单.txt", b"proof", "proof", task_id=tid,
                             now=dt(2026, 11, 5, 11, 0))
    v = workflow.apply_action(conn, tid, assignee, action="submit_close", version=v, note="已完成",
                              file_ids=[f["file_id"]], now=dt(2026, 11, 6, 10, 0), notify=False)["version"]
    v = workflow.apply_action(conn, tid, reviewer, action="approve_dept", version=v,
                              now=dt(2026, 11, 7, 10, 0), notify=False)["version"]
    workflow.apply_action(conn, tid, "zhangwei", action="approve_final", version=v,
                          now=dt(closed_on[0], closed_on[1], closed_on[2], 16, 0), notify=False)
    return tid


def _open_task(conn, title, due, *, owner=11, type_id=2, helpers=(), assign=True):
    t = _new(conn, title, due, owner=owner, type_id=type_id, helpers=helpers)
    tid = t["id"]
    if assign:
        _assign(conn, tid, owner)
    return tid


@pytest.fixture
def dataset(conn):
    ids = {}
    # A：按时闭环（截止 11-20，销号 11-15）
    ids["A"] = _closed_task(conn, "事项A-按时闭环", "2026-11-20", (2026, 11, 15))
    # B：超期闭环（截止 11-25，销号 11-28）
    ids["B"] = _closed_task(conn, "事项B-超期闭环", "2026-11-25", (2026, 11, 28))
    # C：已到期仍在推进（截止 11-26）
    ids["C"] = _open_task(conn, "事项C-到期未闭环", "2026-11-26")
    # D：尚未到期（截止 12-05）
    ids["D"] = _open_task(conn, "事项D-尚未到期", "2026-12-05")
    # E：11-22 到期，12-02 才销号（跨统计日）
    ids["E"] = _closed_task(conn, "事项E-跨月销号", "2026-11-22", (2026, 12, 2))
    # F：电力营销部主办（协办工程管理部），年度专项，截止 12-10，未到期
    ids["F"] = _open_task(conn, "事项F-协办不重复计数", "2026-12-10", owner=12, type_id=3, helpers=(11,))
    return ids


def _dept_row(stats, name):
    return [r for r in stats["by_dept"] if r["name"] == name][0]


def _type_row(stats, name):
    return [r for r in stats["by_type"] if r["name"] == name][0]


def test_stats_as_of_2026_11_30(conn, dataset):
    stats = workflow.compute_stats(conn, as_of=date(2026, 11, 30))
    assert stats["as_of"] == "2026-11-30"
    t = stats["totals"]
    # 分母 = 11-30 已到期：A、B、C、E（D、F 未到期）
    assert t["tasks"] == 6
    assert t["expired"] == 4
    # 11-30 前已销号：A、B（E 在 12-02 才销号，不算）
    assert t["closed"] == 2
    assert t["on_time"] == 1
    assert t["overdue_closed"] == 1
    assert t["overdue_open"] == 2
    assert t["not_due"] == 2
    assert t["closed_all"] == 2
    assert t["in_progress"] == 4
    assert t["close_rate"] == 50.0 and t["close_rate_text"] == "50.0%"
    assert t["on_time_rate"] == 25.0 and t["on_time_rate_text"] == "25.0%"
    assert stats["status_counts"] == {"open": 2, "overdue_open": 2, "on_time_closed": 1, "late_closed": 1}

    # 部门明细：工程管理部（A~E），电力营销部（F，协办工程管理部不重复计数）
    eng = _dept_row(stats, "工程管理部")
    assert (eng["tasks"], eng["expired"], eng["closed"], eng["on_time"], eng["overdue_closed"],
            eng["overdue_open"], eng["not_due"]) == (5, 4, 2, 1, 1, 2, 1)
    market = _dept_row(stats, "电力营销部")
    assert (market["tasks"], market["expired"], market["closed"], market["not_due"]) == (1, 0, 0, 1)
    assert sum(r["tasks"] for r in stats["by_dept"]) == t["tasks"]
    assert sum(r["expired"] for r in stats["by_dept"]) == t["expired"]

    # 类型明细：月度 5 项，年度专项 1 项
    month = _type_row(stats, "月度")
    assert (month["tasks"], month["expired"], month["closed"], month["on_time"]) == (5, 4, 2, 1)
    annual = _type_row(stats, "年度专项")
    assert (annual["tasks"], annual["expired"], annual["not_due"]) == (1, 0, 1)

    # 摘要文案
    assert workflow.stats_banner_summary(stats) == "统计日 2026-11-30 · 已到期 4 项 · 闭环率 50.0% · 如期闭环率 25.0%"


def test_stats_as_of_2026_12_31_includes_later_closures(conn, dataset):
    stats = workflow.compute_stats(conn, as_of="2026-12-31")
    t = stats["totals"]
    # 全部 6 项均已到期；A、B、E 已销号；D、F 仍未到期→已到期未闭环
    assert (t["tasks"], t["expired"], t["closed"], t["on_time"], t["overdue_closed"], t["overdue_open"],
            t["not_due"]) == (6, 6, 3, 1, 2, 3, 0)
    assert t["close_rate"] == 50.0
    assert t["on_time_rate"] == 16.7
    assert stats["status_counts"] == {"open": 0, "overdue_open": 3, "on_time_closed": 1, "late_closed": 2}

    market = _dept_row(stats, "电力营销部")
    assert (market["expired"], market["overdue_open"]) == (1, 1)


def test_stats_zero_denominator_and_filters(conn, dataset):
    # 分母为零：显示“—”
    early = workflow.compute_stats(conn, as_of=date(2026, 1, 1))
    assert early["totals"]["expired"] == 0
    assert early["totals"]["close_rate"] is None
    assert early["totals"]["close_rate_text"] == "—"
    assert early["totals"]["on_time_rate_text"] == "—"

    # 按部门筛选
    only_market = workflow.compute_stats(conn, as_of=date(2026, 11, 30), dept_id=12)
    assert only_market["totals"]["tasks"] == 1
    assert only_market["totals"]["expired"] == 0
    assert only_market["totals"]["close_rate_text"] == "—"
    assert [r["name"] for r in only_market["by_dept"]] == ["电力营销部"]

    # 按类型筛选
    only_annual = workflow.compute_stats(conn, as_of=date(2026, 11, 30), type_id=3)
    assert only_annual["totals"]["tasks"] == 1 and only_annual["totals"]["not_due"] == 1

    # 部门负责人只能看本部门（restrict_dept_ids）
    restricted = workflow.compute_stats(conn, as_of=date(2026, 11, 30), restrict_dept_ids=[11])
    assert restricted["totals"]["tasks"] == 5
    assert restricted["totals"]["closed"] == 2
    empty = workflow.compute_stats(conn, as_of=date(2026, 11, 30), restrict_dept_ids=[])
    assert empty["totals"]["tasks"] == 0


# ---------------------------------------------------------------------------
# 接口与页面权限
# ---------------------------------------------------------------------------

def test_stats_api_permissions(client, conn, dataset):
    # 未登录 → 401
    r = client.get("/api/v1/stats")
    assert r.status_code == 401 and r.json()["code"] == "UNAUTHENTICATED"

    # 经办人无统计权限
    login(client, "wangfang")
    r = client.get("/api/v1/stats")
    assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN"
    assert client.get("/stats").status_code == 403
    assert client.get("/ledger").status_code == 403

    # 高管（全公司只读）：看全部 6 项
    login(client, "fengjun")
    r = client.get("/api/v1/stats", params={"as_of": "2026-11-30"})
    assert r.status_code == 200
    body = r.json()
    assert body["totals"]["expired"] == 4 and body["totals"]["close_rate"] == 50.0
    assert client.get("/stats").status_code == 200
    assert client.get("/ledger").status_code == 200
    # 高管不能建单、不能改配置、不能触发提醒
    r = client.post("/api/v1/tasks", json={"title": "x"})
    assert r.status_code == 403
    assert client.get("/tasks/new").status_code == 403
    assert client.get("/admin/config").status_code == 403
    assert client.post("/api/v1/jobs/reminders").status_code == 403

    # 部门负责人（李强，工程管理部）：只能看本部门 5 项
    login(client, "liqiang")
    r = client.get("/api/v1/stats", params={"as_of": "2026-11-30"})
    assert r.status_code == 200
    body = r.json()
    assert body["totals"]["tasks"] == 5 and body["totals"]["closed"] == 2
    assert [d["dept_name"] if "dept_name" in d else d["name"] for d in body["by_dept"]] == ["工程管理部"]
    # 越权查看其他部门统计 → 403
    r = client.get("/api/v1/stats", params={"dept_id": 12})
    assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN"
    # 统计页面可用，但不显示别的部门
    r = client.get("/stats")
    assert r.status_code == 200
    text = r.text
    assert "工程管理部" in text and "电力营销部" not in text
    # 非管理员不能访问配置页与提醒接口
    assert client.get("/admin/config").status_code == 403
    assert client.post("/api/v1/jobs/reminders").status_code == 403

    # 管理员：全部
    login(client, "zhangwei")
    r = client.get("/api/v1/stats", params={"as_of": "2026-11-30"})
    assert r.status_code == 200 and r.json()["totals"]["tasks"] == 6
    # 非法日期
    r = client.get("/api/v1/stats", params={"as_of": "2026/11/30"})
    assert r.status_code == 422 and r.json()["code"] == "VALIDATION_ERROR"


def test_ledger_bucket_filter_and_visibility(client, conn, dataset):
    # 高管：台账按统计口径筛选
    login(client, "fengjun")
    r = client.get("/api/v1/tasks", params={"bucket": "due", "as_of": "2026-11-30", "page_size": 50})
    assert r.status_code == 200
    ids = {it["id"] for it in r.json()["items"]}
    assert ids == {dataset["A"], dataset["B"], dataset["C"], dataset["E"]}

    r = client.get("/api/v1/tasks", params={"bucket": "closed", "as_of": "2026-11-30", "page_size": 50})
    assert {it["id"] for it in r.json()["items"]} == {dataset["A"], dataset["B"]}

    r = client.get("/api/v1/tasks", params={"bucket": "on_time", "as_of": "2026-11-30", "page_size": 50})
    assert {it["id"] for it in r.json()["items"]} == {dataset["A"]}

    r = client.get("/api/v1/tasks", params={"bucket": "overdue_open", "as_of": "2026-11-30", "page_size": 50})
    assert {it["id"] for it in r.json()["items"]} == {dataset["C"], dataset["E"]}

    # 部门负责人台账只看本部门主办或协办的事项（F 主办为电力营销部，协办工程管理部 → 可见）
    login(client, "liqiang")
    r = client.get("/api/v1/tasks", params={"page_size": 50})
    assert r.status_code == 200
    items = r.json()["items"]
    assert {it["id"] for it in items} == {dataset["A"], dataset["B"], dataset["C"], dataset["D"], dataset["E"], dataset["F"]}

    # 经办人台账：只能看到自己经办的事项
    login(client, "wangfang")
    r = client.get("/api/v1/tasks", params={"page_size": 50})
    assert r.status_code == 200
    assert {it["id"] for it in r.json()["items"]} == {dataset["A"], dataset["B"], dataset["C"], dataset["D"], dataset["E"]}
    # 经办人查看他人经办的事项（sunhao 的 F）→ 403
    r = client.get(f"/api/v1/tasks/{dataset['F']}")
    assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN"
    assert client.get(f"/tasks/{dataset['F']}").status_code == 403


def test_due_day_and_future_items_match_drilldown(conn):
    _new(conn, "今天截止", "2026-11-20")
    _new(conn, "未来事项", "2026-12-01", occurred="2026-11-22")
    admin = workflow.user_context(conn, "zhangwei")
    for day, overdue in [("2026-11-20", 0), ("2026-11-21", 1)]:
        stats = workflow.compute_stats(conn, as_of=day)
        total = stats["totals"]
        assert total["tasks"] == total["expired"] == 1
        assert total["overdue_open"] == stats["status_counts"]["overdue_open"] == overdue
        assert total["due_today_open"] == 1 - overdue
        for bucket in ("overdue_open", "not_due"):
            assert workflow.list_tasks(conn, admin, bucket=bucket, as_of=day)["total"] == total[bucket]


def test_stats_drilldown_excludes_helper_only_but_regular_ledger_keeps_it(conn, dataset):
    leader = workflow.user_context(conn, "liqiang")
    result = workflow.list_tasks(conn, leader, bucket="not_due", as_of="2026-11-30")
    assert [t["id"] for t in result["items"]] == [dataset["D"]]
    assert dataset["F"] in {t["id"] for t in workflow.list_tasks(conn, leader)["items"]}
