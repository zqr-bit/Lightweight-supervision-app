"""企业微信对接封装：OAuth 登录、通讯录同步、应用消息。

所有接口路径按企业微信官方文档「自建应用」编写，密钥由后端保管，前端不接触。
未配置 WECOM_CORP_ID / WECOM_AGENT_ID / WECOM_SECRET 时：
- 开发环境（APP_ENV != prod）：登录走本地模拟登录；消息发送走本地模拟日志（jobs.py 处理）；
- 生产环境（APP_ENV = prod）：登录提示未配置（503），消息标记失败并重试。

注意：本模块的网络调用尚未与真实企业微信联调，详见 docs/待联调清单.md。
"""

from __future__ import annotations

import threading
import time
import urllib.parse

import httpx

from . import config


class WecomError(Exception):
    """企业微信接口调用失败。"""


class WecomNotConfigured(WecomError):
    """未配置企业微信应用密钥。"""


def is_configured() -> bool:
    return bool(config.WECOM_CORP_ID and config.WECOM_AGENT_ID and config.WECOM_SECRET)


def _require_configured() -> None:
    if not is_configured():
        raise WecomNotConfigured(
            "企业微信应用未配置（需设置 WECOM_CORP_ID / WECOM_AGENT_ID / WECOM_SECRET）"
        )


# ---------------------------------------------------------------------------
# 基础 HTTP 与 access_token
# ---------------------------------------------------------------------------

_token_cache: dict[str, tuple[str, float]] = {}
_token_lock = threading.Lock()


def clear_token_cache() -> None:
    with _token_lock:
        _token_cache.clear()


def _request_json(method: str, path: str, *, params: dict | None = None, body: dict | None = None) -> dict:
    url = config.WECOM_API_BASE + path
    try:
        with httpx.Client(timeout=10.0) as client:
            if method == "GET":
                resp = client.get(url, params=params)
            else:
                resp = client.post(url, params=params, json=body)
    except httpx.HTTPError as exc:
        raise WecomError(f"企业微信接口网络错误：{exc}") from exc
    if resp.status_code != 200:
        raise WecomError(f"企业微信接口 HTTP {resp.status_code}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise WecomError("企业微信接口返回非 JSON 内容") from exc
    if int(data.get("errcode", 0)) != 0:
        raise WecomError(f"企业微信接口错误 {data.get('errcode')}：{data.get('errmsg', '')}")
    return data


def get_access_token(secret: str | None = None, *, force: bool = False) -> str:
    """获取应用 access_token（按密钥缓存，提前 60 秒刷新）。"""
    _require_configured()
    sec = secret or config.WECOM_SECRET
    now = time.time()
    with _token_lock:
        cached = _token_cache.get(sec)
        if not force and cached and cached[1] > now + 60:
            return cached[0]
    data = _request_json("GET", "/cgi-bin/gettoken", params={"corpid": config.WECOM_CORP_ID, "corpsecret": sec})
    token = data["access_token"]
    expires_in = int(data.get("expires_in", 7200) or 7200)
    with _token_lock:
        _token_cache[sec] = (token, now + expires_in)
    return token


# ---------------------------------------------------------------------------
# OAuth 网页授权登录（自建应用内进入）
# ---------------------------------------------------------------------------

def build_oauth_url(state: str, redirect_uri: str) -> str:
    """构造企业微信网页授权链接（snsapi_base 静默授权）。"""
    _require_configured()
    params = {
        "appid": config.WECOM_CORP_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "snsapi_base",
        "state": state,
        "agentid": config.WECOM_AGENT_ID,
    }
    query = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    return f"https://open.weixin.qq.com/connect/oauth2/authorize?{query}#wechat_redirect"


def get_userid_by_code(code: str) -> str:
    """用授权 code 换取企业成员 UserID（/cgi-bin/auth/getuserinfo）。"""
    _require_configured()
    token = get_access_token()
    data = _request_json("GET", "/cgi-bin/auth/getuserinfo", params={"access_token": token, "code": code})
    userid = data.get("userid") or data.get("UserId")
    if not userid:
        raise WecomError("未能从授权码解析成员身份（可能不是企业成员或不在应用可见范围）")
    return str(userid)


# ---------------------------------------------------------------------------
# 通讯录同步（python -m app.jobs sync-org 调用；回调实时同步未启用）
# ---------------------------------------------------------------------------

def fetch_org() -> dict:
    """拉取授权范围内的部门与成员详情，返回中间结构，由 sync_org 写入数据库。"""
    _require_configured()
    token = get_access_token(config.WECOM_CONTACT_SECRET)
    dept_data = _request_json("GET", "/cgi-bin/department/list", params={"access_token": token})
    departments = []
    for d in dept_data.get("department", []) or []:
        parent = d.get("parentid")
        departments.append({
            "dept_id": int(d["id"]),
            "parent_id": int(parent) if parent not in (None, "", 0) else None,
            "name": str(d.get("name", "")).strip(),
            "sort": int(d.get("order", 0) or 0),
        })
    departments.sort(key=lambda x: (x["sort"], x["dept_id"]))

    visible = {d["dept_id"] for d in departments}
    for d in departments:
        if d["parent_id"] not in visible:
            d["parent_id"] = None
    users: dict[str, dict] = {}
    for dept in departments:
        resp = _request_json(
            "GET", "/cgi-bin/user/list",
            params={"access_token": token, "department_id": dept["dept_id"], "fetch_child": 0},
        )
        for u in resp.get("userlist", []) or []:
            uid = u.get("userid")
            if not uid:
                continue
            uid = str(uid)
            status = int(u.get("status", 1) or 0)
            entry = users.setdefault(uid, {
                "userid": uid,
                "name": str(u.get("name", "")).strip(),
                "position": str(u.get("position", "") or "").strip(),
                "active": 1 if status == 1 else 0,
                "main_department": u.get("main_department"),
                "departments": [],
            })
            entry["name"] = str(u.get("name", entry["name"])).strip() or entry["name"]
            entry["position"] = str(u.get("position", "") or "").strip()
            entry["active"] = 1 if status == 1 else 0
            main_dept = u.get("main_department")
            try:
                main_dept = int(main_dept) if main_dept is not None else None
            except (TypeError, ValueError):
                main_dept = None
            entry["main_department"] = main_dept
            isleader = int(u.get("isleader", 0) or 0) == 1
            flags = u.get("is_leader_in_dept") or []
            for index, did in enumerate(u.get("department", []) or []):
                try:
                    did = int(did)
                except (TypeError, ValueError):
                    continue
                if did not in visible:
                    continue
                leader = (str(flags[index]) == "1") if index < len(flags) else (isleader and did == main_dept)
                prev = next((m for m in entry["departments"] if m["dept_id"] == did), None)
                if prev:
                    prev["is_leader"] = int(leader or prev["is_leader"])
                else:
                    entry["departments"].append({"dept_id": did, "is_leader": int(leader)})
    return {"departments": departments, "users": list(users.values())}


def sync_org(conn, now=None) -> dict:
    """把企微通讯录写入本地 departments / users / memberships。

    - 部门、成员以企微为准更新（active=1）；
    - 企微中已不存在或停用的成员标记 active=0，保留其历史办理记录，未完事项进入转交清单；
    - 撤销离职及跨部门调出人员的额外授权，交接未完事项。
    """
    from . import db, workflow, org_changes
    from .timeutil import now_bj
    now = now or now_bj()
    if config.MDM_PILOTS is not None:
        raise WecomError("中台试用期间停用企微全量覆盖")
    org = fetch_org()
    if not org["departments"] or not org["users"] or not any(u["active"] and u["departments"] for u in org["users"]):
        raise WecomError("通讯录返回空数据，已保留上次同步结果")
    if any(not u.get("userid") or u["userid"] == org_changes.SYSTEM for u in org["users"]):
        raise WecomError("成员标识无效，已保留上次同步结果")
    with db.tx(conn):
        # An incomplete response may reflect a visibility change. Explicit deactivation
        # still revokes access. An empty installation can bootstrap its first admin.
        admins = set(workflow.list_active_admins(conn))
        if not admins or not admins.isdisjoint(u["userid"] for u in org["users"]):
            result = _apply_org(conn,org,now)
            conn.execute("DELETE FROM app_settings WHERE key='org_visibility_hold'")
            return result
        conn.execute("INSERT OR IGNORE INTO app_settings(key,value) VALUES ('org_visibility_hold','1')")
    raise WecomError("通讯录未包含任何现有管理员，已保留上次结果并暂停发信。请核对企微可见范围或完成离职交接后重新同步")


def _apply_org(conn,org,now):
    from . import org_changes
    dept_ids: list[int] = []
    previous = org_changes.snapshot(conn)
    for d in org["departments"]:
        dept_ids.append(d["dept_id"])
        conn.execute(
            """INSERT INTO departments (dept_id, parent_id, name, sort, active) VALUES (?, ?, ?, ?, 1)
               ON CONFLICT(dept_id) DO UPDATE SET
                 parent_id = excluded.parent_id, name = excluded.name,
                 sort = excluded.sort, active = 1""",
            (d["dept_id"], d["parent_id"], d["name"], d["sort"]),
        )
    if dept_ids:
        ph = ",".join("?" * len(dept_ids))
        conn.execute(f"UPDATE departments SET active = 0 WHERE dept_id NOT IN ({ph})", dept_ids)
    seen: set[str] = set()
    for u in org["users"]:
        seen.add(u["userid"])
        conn.execute(
            """INSERT INTO users (userid, name, position, active) VALUES (?, ?, ?, ?)
               ON CONFLICT(userid) DO UPDATE SET
                 name = excluded.name, position = excluded.position, active = excluded.active""",
            (u["userid"], u["name"], u["position"], u["active"]),
        )
        conn.execute("DELETE FROM memberships WHERE userid = ?", (u["userid"],))
        for dep in u["departments"]:
            if dep["dept_id"] in dept_ids:
                conn.execute(
                    "INSERT OR IGNORE INTO memberships (userid, dept_id, is_leader) VALUES (?, ?, ?)",
                    (u["userid"], dep["dept_id"], dep["is_leader"]),
                )
    existing = [r["userid"] for r in conn.execute("SELECT userid FROM users").fetchall()]
    for uid in existing:
        if uid not in seen:
            conn.execute("UPDATE users SET active = 0 WHERE userid = ?", (uid,))
    changes = org_changes.reconcile(conn, previous, now)
    return {"departments": len(org["departments"]), "users": len(org["users"]), **changes}


# ---------------------------------------------------------------------------
# 应用消息
# ---------------------------------------------------------------------------

def send_text(userid: str, content: str, *, deduplicate: bool = False) -> None:
    """发送文本应用消息（/cgi-bin/message/send）。失败抛 WecomError，由调用方记录并重试。"""
    if not config.pilot_allowed(userid):
        raise WecomError("接收人不在试用名单中")
    _require_configured()
    token = get_access_token()
    try:
        agent_id: int | str = int(config.WECOM_AGENT_ID)
    except (TypeError, ValueError):
        agent_id = config.WECOM_AGENT_ID
    data = _request_json(
        "POST", "/cgi-bin/message/send",
        params={"access_token": token},
        body={
            "touser": userid,
            "msgtype": "text",
            "agentid": agent_id,
            "text": {"content": content},
            "duplicate_check_interval": 1800,
            **({"enable_duplicate_check": 1} if deduplicate else {}),
        },
    )
    invalid = str(data.get("invaliduser") or "")
    if (invalid and userid in invalid.split("|")) or userid in str(data.get("unlicenseduser") or "").split("|"):
        raise WecomError("接收人不在应用可见范围或账号无效")
