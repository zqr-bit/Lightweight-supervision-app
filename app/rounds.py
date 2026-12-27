"""A proof and a report belong to the work assigned after the last material change."""
import re


def current(conn, task_id):
    row = conn.execute("SELECT * FROM task_rounds WHERE task_id=? ORDER BY event_id DESC LIMIT 1",
                       (task_id,)).fetchone()
    return dict(row) if row else {}


def boundary(conn, task_id):
    return current(conn, task_id).get("event_id", 0)


def short_correction(before, after):
    # An explicit admin choice is required even for a one-character change.
    before, after = before or "", after or ""
    start = 0
    while start < min(len(before),len(after)) and before[start] == after[start]:
        start += 1
    a,b = before[start:],after[start:]
    while a and b and a[-1] == b[-1]:
        a,b = a[:-1],b[:-1]
    return max(len(a),len(b)) <= 1


def record(conn, tid, eid, changed_at, title, note, *, legacy=False):
    conn.execute("""INSERT INTO task_rounds(event_id,task_id,changed_at,old_title,change_note)
                    VALUES(?,?,?,?,?)""",(eid,tid,changed_at,title,note))
    # Preserve the original expiry and owner. Old drafts never populate a new submission.
    for mode in ("progress","close"):
        key = f"fill-{tid}-{mode}"
        conn.execute("UPDATE editor_drafts SET draft_key=? WHERE draft_key=?",
                     (f"archived-{eid}-{key}",key))
    if legacy:
        return  # Backfilling the timeline must not change the live delivery queue.
    # A new assignment can have a reminder in a slot already used by the previous assignment.
    conn.execute("""UPDATE notifications SET dedup_key=dedup_key || ':prior:' || id,
        last_error=CASE WHEN status IN ('pending','failed') THEN 'assignment_changed' ELSE last_error END,
        status=CASE WHEN status IN ('pending','failed') THEN 'cancelled' ELSE status END
        WHERE task_id=? AND kind='remind_regular' AND status IN ('pending','failed','sent')
        AND dedup_key NOT LIKE '%:prior:%'""",(tid,))


def upgrade(conn):
    """Backfill identifiable legacy changes once. Never guess the owner of unversioned proofs."""
    if conn.execute("SELECT 1 FROM app_settings WHERE key='work_rounds_v1'").fetchone():
        return
    # In the legacy event format the system-generated change summary precedes the first full stop.
    rows = conn.execute("""SELECT e.* FROM events e
        WHERE e.action IN ('amend','transfer')
          AND NOT EXISTS (SELECT 1 FROM task_rounds r WHERE r.event_id=e.id)
        ORDER BY e.id DESC""").fetchall()
    for row in rows:
        note = row["note"] or ""
        if note.endswith("。管理员确认仅订正错别字，办理要求不变"):
            continue
        summary = note.partition("。")[0]
        if row["action"] != "transfer" and not re.search(r"(?:更正：|、)(标题|描述|来源|类型|主办部门|经办人|产生时间)",summary):
            continue
        old = conn.execute("""SELECT title FROM task_history WHERE task_id=? AND changed_at=?
            ORDER BY version LIMIT 1""",(row["task_id"],row["created_at"])).fetchone()
        record(conn,row["task_id"],row["id"],row["created_at"],old["title"] if old else "",note,legacy=True)
    conn.execute("INSERT INTO app_settings(key,value) VALUES('work_rounds_v1','1')")
