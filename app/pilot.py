"""One isolated WeCom delivery check. No role writes, no formal tasks or notifications."""
import argparse
from pathlib import Path
from datetime import timedelta
import json
import secrets

from . import config, db, live, wecom, workflow as wf
from .management import DIRECTORY
from .timeutil import now_bj, to_iso
from .trial import department_id

TITLE = "【联调测试】数字科技部督办消息接收验证"
KEYS = ("creator", "lead", "worker")
CONFIG = Path("/opt/duban/pilot.json")


def roster():
    try:
        names = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
        if isinstance(names, dict) and set(names) == set(KEYS) and all(
                isinstance(s, str) and s.strip() for s in names.values()) and len(set(names.values())) == 3:
            return {k:names[k] for k in KEYS}
    except (ValueError, OSError):
        pass
    deny("三人联调名单未配置或异常")


def deny(message):
    raise wf.AppError(403, "PILOT_BLOCKED", message)


def validate(conn, run):
    names = roster()
    ids = [run[k] for k in KEYS]
    if not config.MDM_LIVE or not all(ids) or len(set(ids)) != 3 or not all(map(config.pilot_allowed, ids)):
        deny("请核对三人企微账号和正式名册模式")
    rows = conn.execute(DIRECTORY + """
        SELECT s.*,d.name AS dept,d.head_code,d.head_status FROM org_staff s
        JOIN org_units d ON d.code=s.unit_code
        WHERE s.name IN (?,?,?) OR s.wecom_id IN (?,?,?)""",
        (*names.values(), *ids)).fetchall()
    if len(rows) != 3:
        deny("三人中台身份不唯一或缺失")
    for key, name in names.items():
        uid = run[key]
        user = wf.user_context(conn, uid)
        staff = next((r for r in rows if r["wecom_id"] == uid and r["name"] == name), None)
        if not user or user["name"] != name or not staff:
            deny(f"{name} 的在职账号不匹配")
        dept = department_id(staff["unit_code"])
        if dept not in user["dept_ids"] or (key != "creator" and staff["dept"] != "数字科技部"):
            deny(f"{name} 部门不匹配")
        if key == "lead":
            reviewer = wf.resolve_reviewer(conn, dept) or {}
            if (staff["head_code"] != staff["employee_code"] or staff["head_status"] != "matched"
                    or reviewer.get("source") != "leader" or reviewer["userid"] != uid):
                deny("指定人员不是唯一负责人")
            lead_dept = dept
        if key == "worker" and lead_dept != dept:
            deny("经办人与负责人不在同一部门")
    if not set(ids).issubset(live.visible_ids()):
        deny("三人未全部在应用可见范围内")


def snapshot(conn, uid):
    ctx = wf.user_context(conn, uid) or {}
    fields = ("roles", "dept_ids", "managed_dept_ids", "exec_scopes", "is_admin",
              "is_exec_all", "can_create", "is_creator", "leader_dept_ids")
    return json.dumps({k: ctx.get(k) for k in fields}, sort_keys=True)


def current(conn):
    row = conn.execute("SELECT * FROM pilot_runs WHERE closed_at IS NULL").fetchone()
    return dict(row) if row else None


def close(conn, run, reason):
    # The active row is the entire capability. Never restore old role snapshots.
    conn.execute("""UPDATE pilot_runs SET closed_at=?,reason=?,after_json=?,retry_at=NULL
                    WHERE id=? AND closed_at IS NULL""",
                 (to_iso(now_bj()), reason, snapshot(conn, run["creator"]), run["id"]))


def cleanup(conn):
    run = current(conn)
    if run and run["expires"] <= to_iso(now_bj()):
        close(conn, run, "expired")
        return None
    return run


def start(conn, admin, creator, lead, worker):
    with db.tx(conn):
        if not (wf.user_context(conn, admin) or {}).get("is_admin"):
            deny("需要平台管理员")
        if cleanup(conn):
            deny("已有进行中的联调")
        run = dict(creator=creator, lead=lead, worker=worker)
        validate(conn, run)
        now = now_bj()
        rid = "LT-" + secrets.token_hex(10)
        conn.execute("""INSERT INTO pilot_runs
            (id,started_by,creator,lead,worker,started_at,expires,due_on,before_json)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (rid, admin, creator, lead, worker, to_iso(now), to_iso(now + timedelta(hours=2)),
             (now.date() + timedelta(days=7)).isoformat(), snapshot(conn, creator)))
        return rid


def stage(run):
    if not run["dispatched"]:
        return "creator"
    return "worker" if run["assigned"] else "lead"


def mine(conn, uid):
    run = current(conn)
    if run and run["expires"] > to_iso(now_bj()) and run[stage(run)] == uid:
        key = stage(run)
        return dict(id=run["id"], title=TITLE, role=key, due=run["due_on"],
                    names=roster(), ready=key == "creator" or bool(run[key + "_sent"]), expires=run["expires"])


def action(conn, rid, uid, verb):
    with db.tx(conn):
        run = cleanup(conn)
        if not run or run["id"] != rid:
            deny("联调已结束或不存在")
        key = stage(run)
        if verb == "cancel" and uid in {run["creator"], run[key], run["started_by"]}:
            close(conn, run, "cancelled_" + ("creator" if uid == run["creator"] else key))
            return
        if uid != run[key] or verb != key or (key != "creator" and not run[key + "_sent"]):
            deny("无此联调操作权限或消息尚未送达接口")
        try:
            validate(conn, run)
        except (wf.AppError, wecom.WecomError, KeyError, TypeError, ValueError):
            close(conn, run, "identity_block")
        else:
            if run["expires"] <= to_iso(now_bj()):
                close(conn, run, "expired")
            elif key == "worker":
                close(conn, run, "worker_confirmed")
                return
            else:
                field = "dispatched" if key == "creator" else "assigned"
                conn.execute(f"UPDATE pilot_runs SET {field}=?, attempts=0, retry_at=NULL WHERE id=?",
                             (to_iso(now_bj()), rid))
                return
    # Report failure after committing the revocation.
    deny("联调已关闭，请管理员重新核对身份及有效期")


def deliver(conn, rid=None):
    """Single-row outbox. Derive recipient anew under the same lock as cancellation."""
    from .jobs import delivery_block
    if not current(conn):
        return
    with db.tx(conn):
        run = cleanup(conn)
        if not run or (rid and run["id"] != rid) or not run["dispatched"]:
            return
        key = stage(run)
        if run[key + "_sent"] or (run["retry_at"] and run["retry_at"] > to_iso(now_bj())):
            return
        if delivery_block(conn):
            close(conn, run, "delivery_block")
            return
        try:
            validate(conn, run)
            if run["expires"] <= to_iso(now_bj()):
                close(conn, run, "expired")
                return
            prompt = "请指定经办人" if key == "lead" else "请填报进度"
            text = (f"{TITLE}\n{run['id']} · 数字科技部 · {prompt}\n"
                    f"截止 {run['due_on']}\n{config.BASE_URL}/pilot/{run['id']}")
            wecom.send_text(run[key], text, deduplicate=True)
        except (wf.AppError, KeyError, TypeError, ValueError):
            close(conn, run, "identity_block")
        except wecom.WecomError:
            if run["attempts"] >= 2:
                close(conn, run, "send_failed")
            else:
                conn.execute("UPDATE pilot_runs SET attempts=attempts+1,retry_at=? WHERE id=?",
                             (to_iso(now_bj()+timedelta(minutes=1)), run["id"]))
        else:
            conn.execute(f"UPDATE pilot_runs SET {key}_sent=?,retry_at=NULL WHERE id=?",
                         (to_iso(now_bj()), run["id"]))


def send_one(rid):
    conn = db.get_conn()
    try:
        deliver(conn, rid)
    finally:
        conn.close()


def manage(conn, admin, stop=False):
    with db.tx(conn):
        if not (wf.user_context(conn, admin) or {}).get("is_admin"):
            deny("需要平台管理员")
        run = cleanup(conn)
        if stop and run:
            close(conn, run, "admin_stop")
        row = conn.execute("""SELECT id,started_at,expires,dispatched,lead_sent,assigned,worker_sent,
            attempts,retry_at,closed_at,reason,before_json,after_json FROM pilot_runs
            ORDER BY (closed_at IS NULL) DESC, started_at DESC, closed_at DESC LIMIT 1""").fetchone()
        return dict(row) if row else {}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("cmd", choices=["start", "stop", "status"])
    parser.add_argument("--admin", required=True)
    for key in KEYS:
        parser.add_argument("--"+key)
    args = parser.parse_args()
    conn = db.get_conn()
    try:
        if args.cmd == "start":
            start(conn, args.admin, args.creator, args.lead, args.worker)
        print(json.dumps(manage(conn, args.admin, args.cmd == "stop"), ensure_ascii=False))
    except wf.AppError as e:
        parser.error(e.message)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
