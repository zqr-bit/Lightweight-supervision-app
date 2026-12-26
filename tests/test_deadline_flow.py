"""时间边界、改期、闭环后停止提醒。"""
import pytest

from app import jobs, workflow
from conftest import dt
from test_full_closure import build_task, notes, step, upload_proof


@pytest.mark.parametrize("stage", ["pending_assign", "working", "progress_review", "dept_review", "final_review"])
def test_late_recipients_and_reschedule(conn, stage):
    tid = build_task(conn, stage)
    jobs.generate_reminders(conn, now=dt(2026, 11, 20, 23, 59))
    assert not notes(conn, tid, "remind_overdue")
    jobs.generate_reminders(conn, now=dt(2026, 11, 21, 8, 59))
    assert not notes(conn, tid, "remind_overdue")
    now = dt(2026, 11, 21, 9)
    jobs.generate_reminders(conn, now=now)
    recipients = {"liqiang"}
    if stage != "pending_assign":
        recipients.add("wangfang")
    if stage == "final_review":
        recipients.add("zhangwei")
    assert sorted(n["recipient_id"] for n in notes(conn, tid, "remind_overdue")) == sorted(recipients)
    assert jobs.generate_reminders(conn, now=now)["planned"] == 0
    for uid in ("liqiang", "wangfang", "fengjun", "zhaomin", "liuyang"):
        with pytest.raises(workflow.AppError) as exc:
            step(conn, tid, uid, "amend", now, payload={"due_on":"2026-11-30"})
        assert exc.value.status_code == 403
    result = step(conn, tid, "zhangwei", "amend", now, payload={"due_on":"2026-11-30"}, note="调整验收时间")
    assert result["stage"] == stage
    assert all(n["status"] == "cancelled" for n in notes(conn, tid) if n["kind"].startswith("remind_"))
    jobs.generate_reminders(conn, now=dt(2026, 11, 27, 9))
    assert sorted(n["recipient_id"] for n in notes(conn, tid, "remind_upcoming") if n["status"] == "pending") == sorted(recipients)
    jobs.generate_reminders(conn, now=dt(2026, 12, 1, 9))
    assert sorted(n["recipient_id"] for n in notes(conn, tid, "remind_overdue") if n["status"] == "pending") == sorted(recipients)


def test_reschedule_then_close(conn):
    tid = build_task(conn, "working")
    step(conn, tid, "zhangwei", "amend", dt(2026, 11, 22), note="延期验收", payload={"due_on": "2026-11-30"})
    fid = upload_proof(conn, tid, "wangfang")
    step(conn, tid, "wangfang", "submit_close", dt(2026, 11, 23), note="已落实", file_ids=[fid])
    step(conn, tid, "liqiang", "approve_dept", dt(2026, 11, 24))
    step(conn, tid, "zhangwei", "approve_final", dt(2026, 11, 25))
    assert jobs.generate_reminders(conn, now=dt(2026, 12, 1))["planned"] == 0
    totals = workflow.compute_stats(conn, as_of="2026-12-01")["totals"]
    assert (totals["closed"], totals["on_time"], totals["overdue_closed"]) == (1, 1, 0)
