"""Authenticated, per-user autosave for the two editors. Never store the full source text."""
import json
import re
from datetime import timedelta

from . import db, rounds, workflow as wf
from .timeutil import now_bj, to_iso


def load(conn, userid, key):
    row = conn.execute("SELECT body FROM editor_drafts WHERE userid=? AND draft_key=? AND updated_at>?",
                       (userid,key,to_iso(now_bj()-timedelta(days=7)))).fetchone()
    return json.loads(row["body"]) if row else {}


def archived_for(conn, userid, task_id, mode):
    """Only this user's unexpired drafts for this task and form, newest change first."""
    rows = conn.execute("""SELECT r.old_title,r.changed_at,d.body FROM task_rounds r
        JOIN editor_drafts d ON d.draft_key='archived-' || r.event_id || ?
        WHERE r.task_id=? AND d.userid=? AND d.updated_at>?
        ORDER BY r.changed_at DESC,r.event_id DESC""",
        (f"-fill-{task_id}-{mode}",task_id,userid,to_iso(now_bj()-timedelta(days=7)))).fetchall()
    return [dict(title=row["old_title"],changed_at=row["changed_at"][:16].replace("T"," "),
                 draft=json.loads(row["body"])) for row in rows]


def _put(conn, userid, key, body):
    value = json.dumps(body,ensure_ascii=False)
    if len(value.encode()) > 2_000_000:
        raise wf.AppError(413, "DRAFT_SIZE", "草稿过大，请减小单次核对的条数")
    conn.execute("""INSERT INTO editor_drafts(userid,draft_key,body,updated_at) VALUES (?,?,?,?)
        ON CONFLICT(userid,draft_key) DO UPDATE SET body=excluded.body,updated_at=excluded.updated_at""",
        (userid,key,value,to_iso(now_bj())))


def save(conn,user,key,payload):
    uid = user["userid"]
    body = payload.get("body")
    if uid != payload.get("userid"):
        raise wf.AppError(403,"ACCOUNT_CHANGED","登录账号已切换，请重新打开页面")
    if not isinstance(body,dict) or not re.fullmatch("[0-9a-f]{32}",str(body.get("revision",""))):
        raise wf.AppError(422,"INVALID_DRAFT","草稿格式有误")
    with db.tx(conn):
        conn.execute("DELETE FROM editor_drafts WHERE updated_at<=?",(to_iso(now_bj()-timedelta(days=7)),))
        prev = load(conn,uid,key)
        if prev == body:
            return {"saved":True}
        if prev.get("revision") == body["revision"] or prev.get("revision") != payload.get("previous"):
            raise wf.AppError(409,"DRAFT_CONFLICT","其他页面已更新该草稿，请刷新核对，避免覆盖或重复派发")
        if key == "new" and user["can_create"]:
            items = body.get("items")
            if not isinstance(items,list) or any(not isinstance(i,dict) for i in items):
                raise wf.AppError(422,"INVALID_DRAFT","事项清单有误")
            if body.get("file_id"):
                file = wf.get_file_for_user(conn,user,int(body["file_id"]))
                if file["purpose"] != "minutes":
                    raise wf.AppError(422,"INVALID_DRAFT","来源纪要有误")
        elif (match := re.fullmatch(r"fill-([0-9]{1,12})-(progress|close)",key)):
            tid = int(match[1])
            task = wf.get_task_row_or_404(conn,tid)
            if "report" not in wf.allowed_actions(conn,user,task):
                raise wf.AppError(409,"STAGE_CONFLICT","事项已转交或不在填报阶段，不能继续保存")
            if body.get("round_id",0) != rounds.boundary(conn,tid):
                raise wf.AppError(409,"WORK_CHANGED","办理内容已变更，请查看变更并重新核对材料")
            if body.get("uploaded"):
                if not isinstance(body["uploaded"],list) or not all(isinstance(f,dict) for f in body["uploaded"]):
                    raise wf.AppError(422,"INVALID_DRAFT","附件格式有误")
                wf._validate_proof_files(conn,tid,uid,[f.get("file_id") for f in body["uploaded"]])
        else:
            raise wf.AppError(403,"FORBIDDEN","无权保存该草稿")
        _put(conn,uid,key,body)
    return {"saved":True}


def check_submission(conn, task, uid, action, payload, note, file_ids):
    """Run under the workflow write lock, before binding files or inserting the event."""
    tid = task["id"]
    if payload.get("userid",uid) != uid:
        raise wf.AppError(403,"ACCOUNT_CHANGED","当前登录账号已变化，请重新打开事项")
    key = f"fill-{tid}-" + ("close" if action=="submit_close" else "progress")
    body = load(conn,uid,key)
    revision = payload.get("draft_revision")
    if not body and revision is None:
        return  # Direct submissions without a saved draft are supported.
    if (not body or revision != body["revision"] or
            (body.get("note") or "").strip() != note or
            [f["file_id"] for f in body.get("uploaded",[])] != file_ids):
        raise wf.AppError(409,"DRAFT_CONFLICT","另一处已保存新版或草稿已过期。本页未提交，请先查看最新版。")
    if body.get("round_id",0) != rounds.boundary(conn,tid):
        raise wf.AppError(409,"WORK_CHANGED","办理内容已变更，请重新核对材料")
    conn.execute("DELETE FROM editor_drafts WHERE userid=? AND draft_key=?",(uid,key))


def finish_batch(conn,uid,request_id,result):
    """Commit the unselected items and the receipt alongside the tasks, even if the response is lost."""
    draft = load(conn,uid,"new")
    if draft.get("pending") != request_id:
        return
    left = [i for i in draft["items"] if not i.get("enabled")]
    if len(draft["items"])-len(left) != result["count"]:
        raise wf.AppError(409,"DRAFT_CONFLICT","派发清单已变化，请重新核对")
    draft.update(items=left,active=0,revision=request_id+"-done",pending=None,receipt=result["items"])
    if not left:
        draft.update(file_id=None,name="")
    _put(conn,uid,"new",draft)
