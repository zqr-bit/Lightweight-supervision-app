"""前端交互：建单步骤、中文文件选择、台账统计日说明。"""

from __future__ import annotations

from conftest import login
from app import workflow


def test_create_page_uses_chinese_file_picker_and_steps(client, demo_db):
    login(client, "zhangwei")
    page = client.get("/tasks/new")
    assert page.status_code == 200
    html = page.text
    assert "选择文件" in html
    assert "未选择文件" in html
    assert 'id="minutesFile"' in html
    assert "Choose File" not in html
    assert 'data-step="1"' in html and 'data-step="3"' in html
    assert "确认派发" in html
    assert "syncStepFromForm" in html
    assert "档案库" not in html and "项目选择" not in html and "加签" not in html


def test_fill_close_page_uses_chinese_file_picker(client, conn):
    t = workflow.create_task(conn, "zhangwei", {
        "title": "闭环附件选择", "description": "", "source": "验收",
        "occurred_on": "2026-11-10", "due_on": "2026-11-20",
        "type_id": 1, "owner_dept_id": 11, "helper_dept_ids": [],
    }, notify=False)
    workflow.apply_action(conn, t["id"], "liqiang", action="assign", version=1,
                          assignee_id="wangfang", notify=False)
    login(client, "wangfang")
    page = client.get(f"/tasks/{t['id']}/fill", params={"mode": "close"})
    assert page.status_code == 200
    html = page.text
    assert "选择文件" in html
    assert "未选择文件" in html
    assert 'id="proofFile"' in html
    assert "Choose File" not in html
    assert "上传附件" in html


def test_ledger_as_of_inactive_without_bucket(client, demo_db):
    login(client, "zhangwei")
    plain = client.get("/ledger")
    assert plain.status_code == 200
    assert "未选统计口径时，统计日不改变列表" in plain.text
    assert 'id="ledgerAsOf"' in plain.text
    assert "disabled" in plain.text
    assert "统计日只在选择「统计口径」后才会筛选清单" in plain.text

    scoped = client.get("/ledger", params={"bucket": "due", "as_of": "2026-12-31"})
    assert scoped.status_code == 200
    assert "统计日仅配合统计口径筛选清单" in scoped.text
    assert "当前清单" in scoped.text
    assert 'id="ledgerAsOf"' in scoped.text
    # 已选口径时统计日可改
    assert 'id="ledgerAsOf" value="2026-12-31"' in scoped.text
    assert 'id="ledgerAsOf" value="2026-12-31" disabled' not in scoped.text
