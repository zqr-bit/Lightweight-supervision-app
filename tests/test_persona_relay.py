"""按七个独立登录会话，从首页进入实际办理页，再通过 HTTP 接口接力办理。"""
from datetime import timedelta

import pytest

from app.timeutil import today_bj
from conftest import login


DEPTS = {
    11: ("liqiang", "wangfang"), 12: ("zhaomin", "sunhao"),
    13: ("wuqiang", "zhengshuang"), 14: ("xulei", "heping"),
    15: ("malin", "gaoyuan"), 16: ("hanbing", "linna"),
    17: ("chenming", "zhoutao"),
}


@pytest.mark.parametrize("owner", DEPTS)
@pytest.mark.parametrize("late,returns", [(False, False), (True, True)])
def test_persona_relay(client, conn, late, returns, owner):
    helper_dept = owner + 1 if owner < 17 else 11
    manager, worker = DEPTS[owner]
    helper, outsider = DEPTS[helper_dept]
    creator, executive, final = "liuyang", "songtao" if late else "fengjun", "zhangwei"
    actors = (creator, manager, worker, helper, executive, final, outsider)
    cookies = {}
    for uid in actors:
        client.cookies.clear()
        login(client, uid)
        cookies[uid] = dict(client.cookies)

    def as_user(uid):
        client.cookies.clear()
        client.cookies.update(cookies[uid])
        return client

    today = today_bj()
    title = "跨部门经营测算报告"
    body = dict(title=title, description="提交测算证明", source="经营分析会",
                occurred_on=str(today - timedelta(days=10)), due_on=str(today - timedelta(days=int(late))),
                type_id=1 + owner % 4, owner_dept_id=owner, helper_dept_ids=[helper_dept])
    result = as_user(creator).post("/api/v1/tasks", json=body)
    assert result.status_code == 201, result.text
    tid = result.json()["id"]
    api = f"/api/v1/tasks/{tid}"
    version = 1
    cc = conn.execute("SELECT recipient_id,status FROM notifications WHERE task_id=? AND kind='helper_notice'",
                      (tid,)).fetchall()
    assert [(r["recipient_id"], r["status"]) for r in cc] == [(helper, "sent")]
    assert as_user(manager).get(f"/api/v1/stats?dept_id={helper_dept}").status_code == 403
    assert as_user(worker).get("/api/v1/stats").status_code == 403
    assert as_user(manager).post(api + "/actions", json=dict(action="assign", version=1,
                                assignee_id=outsider)).status_code == 422

    def handoff(current):
        for uid in actors:
            home = as_user(uid).get("/")
            assert home.status_code == 200
            mine = [t for t in home.context["items"] if t["id"] == tid]
            if uid == current == worker and body["type_id"] == 3:
                history = conn.execute("SELECT action FROM events WHERE task_id=? ORDER BY id DESC LIMIT 1",(tid,)).fetchone()
                if history["action"] == "confirm_progress":
                    assert not mine
                    related = client.get("/?tab=related")
                    assert "本月已确认" in related.text
                    assert f'/tasks/{tid}/fill?mode=close' in related.text
                    continue
            assert bool(mine) == (uid == current), (uid, current, version)
            if mine:
                target = mine[0]["my_action"]["href"]
                assert target in home.text
                page = client.get(target, follow_redirects=False)
                assert page.status_code == 200 and title in page.text, (uid, target, page.status_code)
                msg = conn.execute(
                    """SELECT link, status FROM notifications WHERE task_id=? AND recipient_id=?
                       AND dedup_key LIKE 'evt:%' ORDER BY id DESC LIMIT 1""", (tid, uid)
                ).fetchone()
                assert msg and msg["status"] == "sent"
                landing = client.get(msg["link"], follow_redirects=False)
                assert landing.status_code == 200 and title in landing.text
                print(version, uid, target)
        for uid in (helper, executive):
            r = as_user(uid).get(api)
            assert r.status_code == 200 and not r.json()["allowed_actions"]
        assert as_user(outsider).get(api).status_code in (403, 404)

    def act(uid, action, expected, **kw):
        nonlocal version
        handoff(uid)
        r = as_user(uid).post(api + "/actions", json=dict(action=action, version=version, **kw))
        assert r.status_code == 200, r.text
        version += 1
        assert (r.json()["stage"], r.json()["version"]) == (expected, version)

    def submit(n):
        proof = f"proof-{n}.txt"
        r = as_user(worker).post("/api/v1/files", data={"purpose": "proof", "task_id": tid},
                                 files={"file": (proof, proof.encode(), "text/plain")})
        assert r.status_code == 201, r.text
        path = "/api/v1/files/" + str(r.json()["file_id"])
        act(worker, "submit_close", "dept_review", note=f"提交第{n}版", file_ids=[r.json()["file_id"]])
        assert as_user(manager).get(path).content == proof.encode()
        assert as_user(outsider).get(path).status_code in (403, 404)
        assert proof in as_user(manager).get(f"/tasks/{tid}/review").text

    act(manager, "assign", "working", assignee_id=worker)
    act(worker, "report", "progress_review", note="已完成初稿")
    if returns:
        act(manager, "reject", "working", note="补齐测算依据")
        act(worker, "report", "progress_review", note="已补依据")
    act(manager, "confirm_progress", "working")
    assert as_user(worker).post(api + "/actions", json=dict(action="submit_close", version=version,
                                note="无附件", file_ids=[])).status_code == 422
    submit(1)
    if returns:
        act(manager, "reject", "working", note="请补全签字")
        submit(2)
    act(manager, "approve_dept", "final_review")
    for uid in (creator, worker, executive, helper):
        assert as_user(uid).post(api + "/actions", json=dict(action="approve_final", version=version)).status_code == 403
    if returns:
        act(final, "reject", "working", note="补盖章件")
        assert title in as_user(final).get("/?tab=related").text
        submit(3)
        act(manager, "approve_dept", "final_review")
        assert "proof-3.txt" in as_user(final).get(f"/tasks/{tid}/review").text
    act(final, "approve_final", "closed")
    handoff(None)
    assert as_user(final).post(api + "/actions", json=dict(action="approve_final", version=version)).status_code == 409
    totals = as_user(executive).get("/api/v1/stats").json()["totals"]
    assert (totals["expired"], totals["closed"], totals["on_time"], totals["overdue_closed"]) == (1, 1, int(not late), int(late))
    assert as_user(final).post("/api/v1/jobs/reminders").json()["planned"] == 0
    assert conn.execute("SELECT COUNT(*) AS n FROM events WHERE task_id=?", (tid,)).fetchone()["n"] == version
    for uid in (creator, manager, worker, helper, final):
        assert title in as_user(uid).get("/?tab=closed").text, uid
    assert as_user(final).get("/api/v1/tasks?mine=1").json()["total"] == 1
    assert as_user(helper).get("/api/v1/stats").json()["totals"]["tasks"] == 0
    assert as_user(manager).get("/api/v1/stats").json()["totals"]["closed"] == 1
