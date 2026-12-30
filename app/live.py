"""Materialize the intersection of application visibility and the MDM roster."""
import time

from . import config, db, wecom
from .management import DIRECTORY
from .trial import department_id


def visible_ids():
    token = wecom.get_access_token()

    def get(path, **params):
        return wecom._request_json("GET", "/cgi-bin/"+path, params=dict(params, access_token=token))

    agent = get("agent/get", agentid=config.WECOM_AGENT_ID)
    if str(agent.get("agentid")) != str(config.WECOM_AGENT_ID) or int(agent.get("close", 0)):
        raise wecom.WecomError("应用未启用")
    ids = {u["userid"] for u in (agent.get("allow_userinfos") or {}).get("user") or []}
    parties = set((agent.get("allow_partys") or {}).get("partyid") or [])
    for tag in (agent.get("allow_tags") or {}).get("tagid") or []:
        members = get("tag/get", tagid=tag)
        ids.update(u["userid"] for u in members.get("userlist", []))
        parties.update(members.get("partylist", []))
    for party in parties:
        members = get("user/simplelist", department_id=party, fetch_child=1)
        ids.update(u["userid"] for u in members["userlist"])
    return ids


def project(conn, ids):
    """Called within the publication transaction. Keep task history and explicit roles."""
    rows = conn.execute(DIRECTORY + """
        SELECT d.code,d.name AS label,d.head_code,d.head_status,
               s.employee_code,s.wecom_id,s.name
        FROM org_units d JOIN org_staff s ON s.unit_code=d.code ORDER BY d.code
    """).fetchall()
    if not rows:
        raise ValueError("无有效中台组织")
    units = {r["code"]:r for r in rows}
    people = {r["wecom_id"]:r for r in rows if r["wecom_id"] in ids and config.pilot_allowed(r["wecom_id"])}
    existing = {r["userid"]:r["name"] for r in conn.execute("SELECT userid,name FROM users").fetchall()}
    if any(uid in existing and existing[uid]!=r["name"] for uid,r in people.items()):
        raise ValueError("账号姓名不一致，请核实人员身份")
    leaders = {r["employee_code"]:uid for uid,r in people.items()}
    target = {(uid,department_id(r["code"])):0 for uid,r in people.items()}
    for code,r in units.items():
        if r["head_status"]=="matched" and r["head_code"] in leaders:
            target[leaders[r["head_code"]],department_id(code)] = 1
    old = {(m["userid"],m["dept_id"]):m["is_leader"] for m in
           conn.execute("SELECT * FROM memberships").fetchall()}
    for (uid,dept), lead in old.items():
        if lead and not target.get((uid,dept)):
            conn.execute("""INSERT INTO reviewer_holds(task_id)
                SELECT id FROM tasks WHERE owner_dept_id=? AND reviewer_id=?
                AND stage NOT IN ('closed','cancelled') ON CONFLICT DO NOTHING""",(dept,uid))
    for (uid,dept), lead in target.items():
        if lead and not old.get((uid,dept)):
            conn.execute("""DELETE FROM reviewer_holds WHERE task_id IN
                (SELECT id FROM tasks WHERE owner_dept_id=? AND reviewer_id=?)""",(dept,uid))
    for key in old.keys()-target.keys():
        conn.execute("DELETE FROM memberships WHERE userid=? AND dept_id=?",key)
    if (old == target and set(people) == {r["userid"] for r in conn.execute(
            "SELECT userid FROM users WHERE active=1").fetchall()} and
            {department_id(k):r["label"] for k,r in units.items()} == {
                r["dept_id"]:r["name"] for r in conn.execute(
                    "SELECT dept_id,name FROM departments WHERE dept_id<>1 AND active=1").fetchall()}):
        return len(people)
    conn.execute("UPDATE departments SET active=0 WHERE dept_id<>1 AND active=1")
    conn.execute("UPDATE users SET active=0 WHERE active=1")
    for code,r in units.items():
        conn.execute("""INSERT INTO departments(dept_id,name,active) VALUES(?,?,1)
          ON CONFLICT(dept_id) DO UPDATE SET name=excluded.name, active=1""",(department_id(code),r["label"]))
    for uid,r in people.items():
        conn.execute("""INSERT INTO users(userid,name,active) VALUES(?,?,1)
          ON CONFLICT(userid) DO UPDATE SET active=1""",(uid,r["name"]))
    for key, lead in target.items():
        if old.get(key)!=lead:
            conn.execute("""INSERT INTO memberships(userid,dept_id,is_leader) VALUES(?,?,?)
                 ON CONFLICT(userid,dept_id) DO UPDATE SET is_leader=excluded.is_leader""",(*key,lead))
    return len(people)


def refresh(conn, force=False):
    if not config.MDM_LIVE:
        return
    from .workflow import AppError
    stamp = time.time()
    def last():
        row = conn.execute("SELECT value FROM app_settings WHERE key='mdm_visible_at'").fetchone()
        return float(row["value"]) if row else 0
    if not force and 0 <= stamp-last() < 60:
        return
    try:
        ids = visible_ids()
        with db.tx(conn):
            if last() > stamp:
                return
            project(conn, ids)
            conn.execute("""INSERT INTO app_settings(key,value) VALUES('mdm_visible_at',?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value""",(str(stamp),))
    except (KeyError, TypeError, ValueError, wecom.WecomError) as exc:
        raise AppError(503,"VISIBILITY_UNAVAILABLE","暂时无法核对企微应用可见范围，请稍后重试") from exc
