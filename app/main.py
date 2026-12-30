"""经营闭环 · FastAPI 入口：页面路由、/api/v1 接口、会话登录与企微授权。"""

from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import json
import math
import secrets
import time
import traceback
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import Body, Depends, FastAPI, File, Form, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.background import BackgroundTask
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import config, db, drafts, jobs, minutes, wecom, workflow, pilot
from .timeutil import cn_date, md, now_bj, today_bj
from .workflow import AppError

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

SESSION_SALT = "db-session-v1"
OAUTH_STATE_SALT = "db-oauth-state-v1"


# ---------------------------------------------------------------------------
# 签名令牌（标准库 HMAC-SHA256，带时间戳；用于会话 Cookie 与 OAuth state）
# ---------------------------------------------------------------------------

def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _token_sig(body: str, salt: str) -> str:
    key = (salt + ":" + config.SECRET_KEY).encode("utf-8")
    return hmac.new(key, body.encode("ascii"), hashlib.sha256).hexdigest()


def dumps_token(data: dict, salt: str) -> str:
    payload = dict(data)
    payload["ts"] = int(time.time())
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    body = _b64e(raw)
    return body + "." + _token_sig(body, salt)


def loads_token(token: str | None, salt: str, max_age: int) -> dict | None:
    """校验签名与有效期；无效、被篡改或过期返回 None。"""
    if not token or "." not in token:
        return None
    body, sig = token.rsplit(".", 1)
    if not hmac.compare_digest(sig, _token_sig(body, salt)):
        return None
    try:
        data = json.loads(_b64d(body).decode("utf-8"))
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    ts = data.get("ts")
    if not isinstance(ts, (int, float)):
        return None
    now = time.time()
    if now - ts > max_age or ts - now > 120:
        return None
    return {k: v for k, v in data.items() if k != "ts"}


# ---------------------------------------------------------------------------
# 启动初始化
# ---------------------------------------------------------------------------

def bootstrap_database() -> None:
    """首次启动自动建表；本地开发环境数据为空时写入演示数据。"""
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    db.init_db()
    conn = db.get_conn()
    try:
        empty = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"] == 0
        if empty and config.DEV_MODE and config.DB_BACKEND == "sqlite":
            from . import seed
            seed.seed_demo(conn)
    finally:
        try:
            conn.close()
        except Exception:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    bootstrap_database()
    yield


app = FastAPI(title="金开新能 · 经营闭环", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


# ---------------------------------------------------------------------------
# 会话与登录
# ---------------------------------------------------------------------------

def make_session_token(userid: str) -> str:
    return dumps_token({"u": userid}, SESSION_SALT)


def read_session_userid(request: Request) -> str | None:
    token = request.cookies.get(config.SESSION_COOKIE)
    data = loads_token(token, SESSION_SALT, config.SESSION_MAX_AGE)
    if not data:
        return None
    uid = data.get("u")
    return str(uid) if uid else None


def safe_next(next_url: str | None, default: str = "/") -> str:
    """仅允许站内相对路径，防止开放重定向。"""
    if not next_url or not isinstance(next_url, str):
        return default
    if not next_url.startswith("/") or next_url.startswith("//") or "\\" in next_url:
        return default
    if next_url.startswith(("/auth/", "/login", "/logout", "/static/")):
        return default
    return next_url


def set_session_cookie(response: Response, userid: str) -> None:
    response.set_cookie(
        config.SESSION_COOKIE, make_session_token(userid),
        max_age=config.SESSION_MAX_AGE, httponly=True, samesite="lax",
        secure=config.BASE_URL.startswith("https://"), path="/",
    )


class PageRedirect(Exception):
    def __init__(self, url: str):
        self.url = url


def _login_redirect_url(request: Request) -> str:
    target = request.url.path + (("?" + request.url.query) if request.url.query else "")
    return "/auth/wecom/login?next=" + quote(target, safe="/?=&")


def page_user(request: Request, conn) -> dict:
    uid = read_session_userid(request)
    if not uid:
        raise PageRedirect(_login_redirect_url(request))
    if config.MDM_LIVE:
        from .live import refresh
        refresh(conn)
    user = workflow.user_context(conn, uid)
    if not user:
        raise PageRedirect(_login_redirect_url(request))
    from . import board
    user["board_access"] = board.scope(conn, user)
    return user


def api_user(request: Request, conn) -> dict:
    uid = read_session_userid(request)
    if not uid:
        raise AppError(401, "UNAUTHENTICATED", "未登录或会话已过期，请重新登录")
    if config.MDM_LIVE:
        from .live import refresh
        refresh(conn)
    user = workflow.user_context(conn, uid)
    if not user:
        raise AppError(401, "UNAUTHENTICATED", "账号不存在或已停用")
    return user


def get_conn():
    conn = db.get_conn()
    try:
        yield conn
    finally:
        conn.close()


def _opt_int(value) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _opt_date(value) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def base_ctx(request: Request, user: dict | None, *, active: str = "", banner_title: str = "",
             banner_summary: str = "") -> dict:
    can_manage = bool(user and (user["is_admin"] or user["is_exec"] or user["managed_dept_ids"]))
    return {
        "request": request,
        "user": user,
        "dev_mode": config.DEV_MODE,
        "active_nav": active,
        "banner_title": banner_title,
        "banner_summary": banner_summary,
        "show_ledger": can_manage,
        "is_home": request.url.path == "/",
        "current_path": request.url.path + (("?" + request.url.query) if request.url.query else ""),
        "notice": request.query_params.get("notice"),
    }


def render(request: Request, name: str, ctx: dict, status_code: int = 200):
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def _error_page(request: Request, status_code: int, code: str, message: str,
                user: dict | None = None):
    pending_assign = 0
    conn = db.get_conn()
    try:
        if user is None:
            uid = read_session_userid(request)
            if uid:
                user = workflow.user_context(conn, uid)
        if user and user.get("is_admin"):
            pending_assign = workflow.pending_assign_count(conn, user)
    finally:
        conn.close()
    ctx = base_ctx(request, user, active="")
    ctx.update({
        "status_code": status_code, "error_code": code, "error_message": message,
        "pending_assign_count": pending_assign,
    })
    return render(request, "error.html", ctx, status_code=status_code)


# ---------------------------------------------------------------------------
# 异常处理
# ---------------------------------------------------------------------------

def _wants_json(request: Request) -> bool:
    path = request.url.path
    return path.startswith("/api/") or path.startswith("/callbacks/") or path == "/healthz"


@app.exception_handler(PageRedirect)
async def page_redirect_handler(request: Request, exc: PageRedirect):
    return RedirectResponse(exc.url, status_code=302)


@app.exception_handler(AppError)
async def app_error_handler(request: Request, exc: AppError):
    if _wants_json(request):
        payload = {"code": exc.code, "message": exc.message}
        if exc.extra:
            payload.update(exc.extra)
        return JSONResponse(payload, status_code=exc.status_code)
    return _error_page(request, exc.status_code, exc.code, exc.message)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    errors = exc.errors()
    first = errors[0] if errors else {}
    loc = ".".join(str(x) for x in first.get("loc", []) if x not in ("body", "query", "path"))
    message = f"请求参数不合规：{loc} {first.get('msg', '')}".strip()
    if _wants_json(request):
        return JSONResponse({"code": "VALIDATION_ERROR", "message": message}, status_code=422)
    return _error_page(request, 422, "VALIDATION_ERROR", message)


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    if _wants_json(request):
        code = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}.get(exc.status_code, "HTTP_ERROR")
        return JSONResponse({"code": code, "message": str(exc.detail)}, status_code=exc.status_code)
    if exc.status_code == 404:
        return _error_page(request, 404, "NOT_FOUND", "页面不存在或已被移除")
    return _error_page(request, exc.status_code, "HTTP_ERROR", str(exc.detail))


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    traceback.print_exc()
    if _wants_json(request):
        return JSONResponse({"code": "INTERNAL_ERROR", "message": "服务暂时不可用，请稍后重试"}, status_code=500)
    return _error_page(request, 500, "INTERNAL_ERROR", "服务暂时不可用，请稍后重试")


# ---------------------------------------------------------------------------
# 认证路由：模拟登录（仅本地）+ 企业微信授权
# ---------------------------------------------------------------------------

def _login_users(conn) -> list[dict]:
    depts = {r["dept_id"]: r["name"] for r in conn.execute("SELECT dept_id, name FROM departments").fetchall()}
    out = []
    for u in conn.execute(
        """SELECT u.* FROM users u WHERE u.active = 1 AND EXISTS (SELECT 1 FROM memberships m WHERE m.userid = u.userid)
           ORDER BY (SELECT MIN(d.sort) FROM memberships m JOIN departments d ON d.dept_id = m.dept_id WHERE m.userid = u.userid), u.userid"""
    ).fetchall():
        user = dict(u)
        mems = conn.execute(
            """SELECT m.dept_id, m.is_leader FROM memberships m JOIN departments d ON d.dept_id = m.dept_id
               WHERE m.userid = ? ORDER BY m.is_leader DESC, d.sort""", (user["userid"],)
        ).fetchall()
        roles = conn.execute("SELECT role, scope_dept_id FROM roles WHERE userid = ?", (user["userid"],)).fetchall()
        tags = []
        dept_text = "、".join(depts.get(m["dept_id"], "") + ("（负责人）" if m["is_leader"] else "") for m in mems)
        for r in roles:
            if r["role"] == "admin":
                tags.append("战略经营部管理员")
            elif r["role"] == "exec":
                tags.append("高管（只读）")
            elif r["role"] == "reviewer":
                tags.append(f"指定审核人 · {depts.get(r['scope_dept_id'], '')}")
        if any(m["is_leader"] for m in mems):
            tags.append("部门负责人")
        if not tags:
            tags.append("经办人")
        out.append({
            "userid": user["userid"], "name": user["name"], "position": user["position"],
            "dept_text": dept_text, "tags": tags, "dept_id": mems[0]["dept_id"] if mems else 0,
        })
    out.sort(key=lambda x: (x["dept_id"], x["userid"]))
    return out


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, conn=Depends(get_conn), next: str = "/"):
    if not config.DEV_MODE:
        return _error_page(request, 403, "MOCK_LOGIN_DISABLED", "生产环境已关闭模拟登录，请从企业微信工作台进入本应用。")
    next_url = safe_next(next)
    uid = read_session_userid(request)
    current_user = workflow.user_context(conn, uid) if uid else None
    ctx = base_ctx(request, None, active="", banner_title="经营闭环",
                   banner_summary="本地模拟登录。请选择一位成员身份进入。")
    ctx.update({"users": _login_users(conn), "next": next_url, "current_user": current_user, "error": None})
    return render(request, "login.html", ctx)


@app.post("/login")
def login_submit(request: Request, conn=Depends(get_conn), userid: str = Form(""), next: str = Form("/")):
    if not config.DEV_MODE:
        return _error_page(request, 403, "MOCK_LOGIN_DISABLED", "生产环境已关闭模拟登录，请从企业微信工作台进入本应用。")
    user = workflow.user_context(conn, userid.strip())
    if not user:
        ctx = base_ctx(request, None, active="", banner_title="经营闭环",
                       banner_summary="本地模拟登录。请选择一位成员身份进入。")
        ctx.update({"users": _login_users(conn), "next": safe_next(next), "current_user": None,
                    "error": "该模拟成员不存在或已停用，请重新选择。"})
        return render(request, "login.html", ctx, status_code=400)
    resp = RedirectResponse(safe_next(next), status_code=302)
    set_session_cookie(resp, userid.strip())
    return resp


@app.get("/logout")
def logout(request: Request):
    target = "/login" if config.DEV_MODE else "/auth/wecom/login"
    resp = RedirectResponse(target, status_code=302)
    resp.delete_cookie(config.SESSION_COOKIE, path="/")
    return resp


@app.get("/auth/wecom/login")
def wecom_login(request: Request, next: str = "/"):
    """企业微信网页授权入口：校验配置后跳转企微授权页；开发环境未配置时转入模拟登录。"""
    next_url = safe_next(next)
    if not wecom.is_configured():
        if config.DEV_MODE:
            return RedirectResponse("/login?next=" + quote(next_url), status_code=302)
        return _error_page(request, 503, "WECOM_NOT_CONFIGURED",
                           "企业微信登录尚未配置（待联调）：请管理员配置 WECOM_CORP_ID、WECOM_AGENT_ID、WECOM_SECRET 环境变量后重启应用。")
    state = secrets.token_urlsafe(24)
    try:
        url = wecom.build_oauth_url(state, f"{config.BASE_URL}/auth/wecom/callback")
    except wecom.WecomError as exc:
        return _error_page(request, 502, "WECOM_ERROR", f"企业微信授权地址生成失败：{exc}")
    token = dumps_token({"state": state, "next": next_url, "n": secrets.token_hex(4)}, OAUTH_STATE_SALT)
    resp = RedirectResponse(url, status_code=302)
    resp.set_cookie(
        config.OAUTH_STATE_COOKIE, token, max_age=config.OAUTH_STATE_MAX_AGE,
        httponly=True, samesite="lax", secure=config.BASE_URL.startswith("https://"),
        path="/auth/wecom",
    )
    return resp


@app.get("/auth/wecom/callback")
def wecom_callback(request: Request, conn=Depends(get_conn), code: str = "", state: str = ""):
    """企业微信授权回调：校验一次性 state → code 换取成员身份 → 建立会话并返回原事项。"""
    token = request.cookies.get(config.OAUTH_STATE_COOKIE)
    if not token or not code or not state:
        return _error_page(request, 400, "OAUTH_STATE_INVALID", "登录请求不完整或已失效，请重新从企业微信进入。")
    data = loads_token(token, OAUTH_STATE_SALT, config.OAUTH_STATE_MAX_AGE)
    if not data:
        return _error_page(request, 400, "OAUTH_STATE_INVALID", "登录请求已失效，请重新从企业微信进入。")
    expected = str(data.get("state", ""))
    if not expected or not hmac.compare_digest(expected, state):
        return _error_page(request, 400, "OAUTH_STATE_INVALID", "登录状态校验失败，请重新从企业微信进入。")
    next_url = safe_next(data.get("next") or "/")
    if not wecom.is_configured():
        return _error_page(request, 503, "WECOM_NOT_CONFIGURED", "企业微信登录尚未配置（待联调）。")
    try:
        userid = wecom.get_userid_by_code(code)
    except wecom.WecomError as exc:
        return _error_page(request, 502, "WECOM_LOGIN_FAILED", f"企业微信登录失败：{exc}")
    if config.MDM_LIVE:
        from .live import refresh
        refresh(conn, force=True)
    user = workflow.user_context(conn, userid)
    if not user:
        resp = _error_page(request, 403, "ACCOUNT_NOT_AVAILABLE",
                           "账号尚未同步到本应用或已停用，请联系战略经营部管理员。")
        resp.delete_cookie(config.OAUTH_STATE_COOKIE, path="/auth/wecom")
        return resp
    resp = RedirectResponse(next_url, status_code=302)
    # 一次性 state：回调成功后立即失效（重放同一链接会因缺少 state cookie 被拒绝）
    resp.delete_cookie(config.OAUTH_STATE_COOKIE, path="/auth/wecom")
    set_session_cookie(resp, userid)
    return resp


@app.get("/callbacks/wecom")
@app.post("/callbacks/wecom")
def wecom_callbacks():
    return JSONResponse(
        {"code": "NOT_IMPLEMENTED", "message": "通讯录变更回调未启用（待联调），当前依赖 python -m app.jobs sync-org 定时同步"},
        status_code=501,
    )


@app.get("/healthz")
def healthz():
    return {"status": "ok", "env": config.APP_ENV, "dev_mode": config.DEV_MODE, "time": now_bj().isoformat()}


# ---------------------------------------------------------------------------
# 页面路由
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def page_home(request: Request, conn=Depends(get_conn),
              tab: str = "todo", type_id: str = "", dept_id: str = "", due: str = ""):
    user = page_user(request, conn)
    tab = tab if tab in ("todo", "related", "closed") else "todo"
    tid, did = _opt_int(type_id), _opt_int(dept_id)
    due_filter = due if due in ("overdue", "today", "3d", "7d", "month") else ""
    today = today_bj()
    data = workflow.home_data(conn, user, today=today, type_id=tid, dept_id=did, due_filter=due_filter or None)
    items = data[tab]
    ctx = base_ctx(request, user, active="home", banner_title="我的待办", banner_summary=data["summary"])
    ctx.update({
        "pilot": pilot.mine(conn,user["userid"]),
        "tab": tab, "items": items, "counts": data["counts"], "data": data,
        "overdue_total": data["overdue_total"],
        "types": workflow.list_task_types(conn), "depts": workflow.dept_options(conn),
        "f_type": tid, "f_dept": did, "f_due": due_filter,
        "today_text": cn_date(today), "today_iso": today.isoformat(),
        "has_filter": bool(tid or did or due_filter),
        "pending_assign_count": data["counts"].get("pending_assign", 0),
        "final_review_count": data["counts"].get("final_review", 0),
    })
    return render(request, "home.html", ctx)


@app.get("/ledger", response_class=HTMLResponse)
def page_ledger(request: Request, conn=Depends(get_conn),
                q: str = "", type_id: str = "", dept_id: str = "", bucket: str = "",
                as_of: str = "", page: str = "1", stage: str = "", period: str = ""):
    user = page_user(request, conn)
    scope_depts = workflow.stats_scope_depts(conn, user)
    tid, did = _opt_int(type_id), _opt_int(dept_id)
    page_no = max(1, _opt_int(page) or 1)
    as_of_date = _opt_date(as_of) or today_bj()
    bucket = bucket if bucket in workflow.BUCKET_SQL else ""
    stage = stage if stage in workflow.STAGE_LABELS else ""
    if scope_depts is not None and did is not None and did not in scope_depts:
        raise AppError(403, "FORBIDDEN", "你没有权限查看该部门的事项")
    if scope_depts is not None and not scope_depts:
        # 仅与本人相关（无管理范围）时不会进入台账页，此处兜底
        raise AppError(403, "FORBIDDEN", "你没有权限查看事项台账")
    annual = period == "year" and bool(bucket and bucket != "overdue")
    page_size = 10
    res = workflow.list_tasks(conn, user, dept_id=did, type_id=tid, bucket=bucket or None,
                              as_of=as_of_date, q=q or None, page=page_no, page_size=page_size,
                              stage=stage or None, annual=annual)
    total = res["total"]
    total_pages = max(1, math.ceil(total / page_size))
    base_params = {k: v for k, v in {"q": q, "type_id": tid, "dept_id": did, "bucket": bucket,
                                     "stage": stage, "period": "year" if annual else "",
                                     "as_of": (as_of_date.isoformat() if bucket else "")}.items() if v not in (None, "")}

    def page_url(n: int) -> str:
        params = dict(base_params)
        if n > 1:
            params["page"] = n
        return "/ledger" + ("?" + urlencode(params) if params else "")

    summary = f"共 {total} 项事项"
    if stage:
        summary += f" · {workflow.STAGE_LABELS[stage]}"
    if bucket:
        summary += f" · 统计日 {as_of_date.isoformat()} · {workflow.BUCKET_LABELS[bucket]}"
    ctx = base_ctx(request, user, active="ledger", banner_title="事项台账", banner_summary=summary)
    ctx.update({
        "items": res["items"], "total": total, "page": page_no, "total_pages": total_pages,
        "has_prev": page_no > 1, "has_next": page_no < total_pages,
        "prev_url": page_url(page_no - 1), "next_url": page_url(page_no + 1),
        "types": workflow.list_task_types(conn), "depts": workflow.dept_options(conn),
        "f_q": q, "f_type": tid, "f_dept": did, "f_bucket": bucket, "f_stage": stage, "annual": annual,
        "bucket_options": workflow.BUCKET_LABELS,
        "stage_options": workflow.STAGE_LABELS,
        "bucket_label": workflow.BUCKET_LABELS.get(bucket, ""),
        "f_as_of": as_of_date.isoformat() if bucket else "",
        "clear_bucket_url": "/ledger" + ("?" + urlencode({k: v for k, v in base_params.items() if k not in ("bucket", "as_of")}) if len(base_params) > 1 else ""),
        "today_iso": today_bj().isoformat(),
        "pending_assign_count": workflow.pending_assign_count(conn, user),
    })
    return render(request, "ledger.html", ctx)


@app.get("/tasks/new", response_class=HTMLResponse)
def page_task_new(request: Request, conn=Depends(get_conn)):
    user = page_user(request, conn)
    if not user["can_create"]:
        raise AppError(403, "FORBIDDEN", "仅战略经营部可新建事项")
    types = [t for t in workflow.list_task_types(conn) if t["active"]]
    pilot = config.MDM_PILOTS is not None and not config.MDM_LIVE
    if pilot:
        from . import trial
        depts, reviewer_json = trial.catalog(conn)
    else:
        depts = workflow.dept_options(conn)
        reviewers = workflow.dept_reviewer_map(conn)
        reviewer_json = {}
        for d in depts:
            rv = reviewers.get(d["dept_id"])
            reviewer_json[str(d["dept_id"])] = None if not rv else {
                "userid": rv["userid"], "name": rv["name"],
                "has_assignees": bool(workflow.assignee_candidates(conn, d["dept_id"], rv["userid"])),
                "source_label": "部门负责人" if rv["source"] == "leader" else "指定审核人",
            }
    office_id = None if pilot else workflow.group_office(depts)
    if office_id:
        rv = reviewer_json.get(str(office_id))
        reviewer_json[str(workflow.DIGITAL_GROUP_ID)] = dict(rv, has_assignees=bool(
            workflow.route_choices(conn, [])),source_label="综合办公室 · 指定经办部门") if rv else None
        depts = depts + [dict(dept_id=workflow.DIGITAL_GROUP_ID,name=workflow.DIGITAL_GROUP,office_id=office_id)]
    samples = []
    if config.SAMPLES_DIR.exists():
        for p in sorted(config.SAMPLES_DIR.glob("*.txt")):
            samples.append({"name": p.name, "content": p.read_text(encoding="utf-8")})
    today = today_bj()
    ctx = base_ctx(request, user, active="new", banner_title="新建事项",
                   banner_summary="两人试用 · 使用中台在职名册模拟办理，不发消息、不生成正式事项单。" if pilot else "上传会议纪要，一次提取全部待办，在清单中核对后批量派发。")
    if config.MDM_LIVE:
        ctx["banner_summary"] = "正式派发将写入事项台账，并向相关人员发送企微消息。请核对主办和协办部门。"
        samples = []
    ctx.update({
        "types": types, "depts": depts, "samples": samples,
        "reviewer_json": reviewer_json,
        "draft": drafts.load(conn,user["userid"],"new"),
        "pilot_trial": pilot, "live_mode": config.MDM_LIVE,
        "helper_names": {k: [v["name"]] if v else [] for k,v in reviewer_json.items()} if pilot else {
            str(d["dept_id"]): [m["name"] for m in workflow.helper_recipients(conn, d["dept_id"])]
            for d in depts
        },
        "today_iso": today.isoformat(),
        "default_due": (today + __import__("datetime").timedelta(days=7)).isoformat(),
        "allowed_exts": "PDF、Word(docx)、文本(txt/md)",
        "max_mb": config.MAX_UPLOAD_BYTES // (1024 * 1024),
    })
    return render(request, "task_new.html", ctx)


@app.get("/tasks/{task_id}", response_class=HTMLResponse)
def page_task_detail(request: Request, conn=Depends(get_conn), task_id: int = 0):
    user = page_user(request, conn)
    task = workflow.get_task_detail(conn, user, task_id)
    ctx = base_ctx(request, user, active="home" if not (user["is_admin"] or user["is_exec"] or user["managed_dept_ids"]) else "ledger",
                   banner_title=task["title"],
                   banner_summary=f"{task['code']} · {task['type_name']} · 主办 {task['owner_dept_name']} · 截止 {task['due_on']}（{task['deadline_text']}）")
    ctx.update({
        "task": task, "events": task["events"],
        "depts": workflow.dept_options(conn),
        "types": [t for t in workflow.list_task_types(conn) if t["active"]],
    })
    return render(request, "task_detail.html", ctx)


@app.get("/tasks/{task_id}/fill", response_class=HTMLResponse)
def page_task_fill(request: Request, conn=Depends(get_conn), task_id: int = 0, mode: str = ""):
    user = page_user(request, conn)
    task = workflow.get_task_detail(conn, user, task_id)
    if task["stage"] != "working":
        return RedirectResponse(f"/tasks/{task_id}?notice=" + quote("当前阶段无需填报，请查看事项详情。"), status_code=302)
    if "report" not in task["allowed_actions"]:
        raise AppError(403, "FORBIDDEN", "仅该事项的经办人可填报进度或申请闭环")
    last_note = (task["latest_note"] or {}).get("note","")
    if mode == "close":
        fill_mode = "close"
    elif mode == "progress":
        fill_mode = "progress"
    else:
        fill_mode = task.get("fill_mode") or "progress"
    ctx = base_ctx(request, user, active="home", banner_title=("申请闭环" if fill_mode == "close" else "填报进度"),
                   banner_summary=f"{task['code']} · {task['title']} · 截止 {task['due_on']}（{task['deadline_text']}）")
    history = drafts.archived_for(conn,user["userid"],task_id,fill_mode)
    ctx.update({
        "task": task, "mode": fill_mode,
        "draft": drafts.load(conn,user["userid"],f"fill-{task_id}-{fill_mode}"),
        "draft_history": history,
        "previous_draft": history[0]["draft"] if history else {},
        "last_note": last_note,
        "reviewer_name": task["reviewer_name"],
        "max_mb": config.MAX_UPLOAD_BYTES // (1024 * 1024),
    })
    return render(request, "task_fill.html", ctx)


_REVIEW_PAGE = {
    "progress_review": {"title": "负责人审核", "action": "confirm_progress", "confirm_label": "确认进度",
                        "confirm_done": "已确认进度", "lead": "经办人已提交工作进度，请确认是否属实并继续推进。"},
    "dept_review": {"title": "负责人审核", "action": "approve_dept", "confirm_label": "审核通过",
                    "confirm_done": "已审核通过，提交战略经营部复核", "lead": "经办人已提交闭环申请及证明附件，请审核是否通过。"},
    "final_review": {"title": "战略经营部复核", "action": "approve_final", "confirm_label": "复核通过并销号",
                     "confirm_done": "已复核通过，事项正式销号", "lead": "主办部门审核已通过，请复核材料后决定是否销号。"},
}


@app.get("/tasks/{task_id}/review", response_class=HTMLResponse)
def page_task_review(request: Request, conn=Depends(get_conn), task_id: int = 0):
    user = page_user(request, conn)
    row = workflow.get_task_row_or_404(conn, task_id)
    stage = row["stage"]
    if stage not in _REVIEW_PAGE:
        return RedirectResponse(f"/tasks/{task_id}?notice=" + quote("当前阶段无需审核，请查看事项详情。"), status_code=302)
    cfg = _REVIEW_PAGE[stage]
    allowed = workflow.allowed_actions(conn, user, row)
    if "sign" in allowed:
        cfg = dict(title="参与签批", action="sign", confirm_label="签批同意",
                   confirm_done="已签批，结果已记录", lead="请核对材料，全部签批完成后交回原审核环节。")
    if cfg["action"] not in allowed:
        if stage == "final_review":
            msg = "当前环节仅战略经营部可复核销号"
        else:
            msg = "当前环节仅主办部门负责人可审核"
        raise AppError(403, "FORBIDDEN", msg)
    task = workflow.get_task_detail(conn, user, task_id)
    submit_event = None
    for e in reversed(task["events"]):
        if e["action"] in ("report", "submit_close"):
            submit_event = e
            break
    ctx = base_ctx(request, user, active="home", banner_title=cfg["title"],
                   banner_summary=f"{task['code']} · {task['title']} · 截止 {task['due_on']}")
    if stage == "progress_review":
        steps = [{"label": "经办人填报进度", "state": "done"},
                 {"label": "负责人确认进度", "state": "current"},
                 {"label": "继续推进 / 申请闭环", "state": "todo"}]
    else:
        steps = [
            {"label": "经办人提交闭环", "state": "done"},
            {"label": "负责人审核", "state": "done" if stage == "final_review" else "current"},
            {"label": "战略经营部复核", "state": "current" if stage == "final_review" else "todo"},
            {"label": "正式销号", "state": "todo"},
        ]
    ctx.update({
        "task": task, "events_desc": list(reversed(task["events"])),
        "stage": stage, "cfg": cfg, "steps": steps, "submit_event": submit_event,
        "reviewer_display": f"{task['owner_dept_name']} · {task['reviewer_name']}",
    })
    return render(request, "task_review.html", ctx)


@app.get("/stats", response_class=HTMLResponse, include_in_schema=False)
@app.get("/board", response_class=HTMLResponse)
def page_board(request: Request, conn=Depends(get_conn), as_of: str = "", dept_id: str = "",
               period: str = "", type_id: str = ""):
    from . import board
    user = page_user(request, conn)
    today = today_bj()
    day = _opt_date(as_of) if as_of else today
    if not day or day > today:
        raise AppError(422, "INVALID_DATE", "统计日不能晚于今天")
    ctx = base_ctx(request, user, active="board")
    if dept_id and not _opt_int(dept_id):
        raise AppError(422, "INVALID_DEPT", "请选择有效部门")
    if not user["board_access"] and request.url.path == "/stats":
        raise AppError(403, "FORBIDDEN", "你没有权限查看统计分析")
    period = period or ("all" if request.url.path == "/stats" else "year")
    ctx.update(board.report(conn, user["board_access"], day, _opt_int(dept_id), period, _opt_int(type_id)))
    ctx["types"] = workflow.list_task_types(conn)
    ctx["years"] = range(today.year, min(today.year - 5, day.year) - 1, -1)
    ctx["can_drill"] = ctx["show_ledger"] and (workflow.stats_scope_depts(conn, user) == user["board_access"]["ids"])
    ctx["today"] = today.isoformat()
    return render(request, "board.html", ctx)


def _config_notifications(conn, limit: int = 60) -> list[dict]:
    rows = conn.execute(
        """SELECT n.*, u.name AS recipient_name, t.code AS task_code, t.title AS task_title
           FROM notifications n LEFT JOIN users u ON u.userid = n.recipient_id
           LEFT JOIN tasks t ON t.id = n.task_id ORDER BY n.id DESC LIMIT ?""", (limit,)
    ).fetchall()
    out = []
    for r in rows:
        n = dict(r)
        n["kind_label"] = workflow.NOTIFY_KIND_LABELS.get(n["kind"], n["kind"])
        n["status_label"] = workflow.NOTIFY_STATUS_LABELS.get(n["status"], n["status"])
        n["created_text"] = n["created_at"][5:16].replace("T", " ")
        n["sent_text"] = n["sent_at"][5:16].replace("T", " ") if n.get("sent_at") else ""
        n["excerpt"] = (n["content"] or "").splitlines()[1] if len((n["content"] or "").splitlines()) > 1 else (n["content"] or "")
        out.append(n)
    return out


def _config_transfers(conn, user: dict) -> list[dict]:
    rows = conn.execute(
        workflow._TASK_SELECT +
        " WHERE t.stage NOT IN ('closed', 'cancelled') ORDER BY t.due_on, t.id"
    ).fetchall()
    from . import signatures
    tasks = []
    for r in rows:
        missing = r["stage"] == "pending_assign" and not workflow.waiting_department(r) and not workflow.assignee_candidates(conn,r["owner_dept_id"],r["reviewer_id"])
        no_final = not workflow.final_reviewers(conn,dict(r))
        stale = signatures.unavailable(conn,r) if r["sign_pending"] else []
        need_reviewer = (not r["reviewer_active"] and r["stage"]!="final_review") or no_final
        if missing or need_reviewer or stale or (r["assignee_id"] and not r["assignee_active"]):
            tasks.append(dict(r, no_candidates=missing, no_final=no_final,
                              lost_signers=stale, need_reviewer=need_reviewer))
    ids = [t["id"] for t in tasks]
    helpers = workflow._helpers_map(conn, ids)
    last_events = workflow._last_events_map(conn, ids)
    mode_events = workflow._last_meaningful_events_map(conn, ids)
    out = []
    today = today_bj()
    disabled = {u["userid"] for u in conn.execute("SELECT userid FROM users WHERE active=0").fetchall()}
    for t in tasks:
        pending_reject = workflow.pending_reject_event(mode_events.get(t["id"]), t["stage"])
        d = workflow.decorate_task(t, helpers.get(t["id"], []), last_events.get(t["id"]), user, today, pending_reject)
        d["assignee_disabled"] = t["assignee_id"] in disabled
        d["reviewer_disabled"] = t["reviewer_id"] in disabled
        d["assignee_inactive"] = bool(t["assignee_id"]) and not bool(t["assignee_active"])
        d["reviewer_inactive"] = t["need_reviewer"]
        d["candidate_assignees"] = [m for m in workflow.assignee_candidates(conn, t["owner_dept_id"],t["reviewer_id"]) if m["userid"] not in (t["reviewer_id"],t["assignee_id"])] if d["assignee_inactive"] else []
        d["candidate_reviewers"] = workflow.handover_candidates(conn,t) if d["reviewer_inactive"] else []
        out.append(d)
    return out


@app.get("/admin/config", response_class=HTMLResponse)
def page_admin_config(request: Request, conn=Depends(get_conn), tab: str = "types"):
    user = page_user(request, conn)
    if not user["is_admin"]:
        raise AppError(403, "FORBIDDEN", "仅战略经营部管理员可访问配置")
    tab = tab if tab in ("types", "roles", "notifications") else "types"
    depts = workflow.dept_options(conn)
    from . import management
    admin_rows = conn.execute(
        """SELECT DISTINCT u.userid, u.name FROM roles r JOIN users u ON u.userid = r.userid
           WHERE r.role = 'admin' AND u.active = 1 ORDER BY u.userid"""
    ).fetchall()
    ctx = base_ctx(request, user, active="config", banner_title="配置",
                   banner_summary="事项类型与提醒规则、组织与权限、转交清单与消息通知")
    ctx.update({
        "tab": tab,
        "types": workflow.list_task_types(conn),
        "depts": depts,
        "all_depts": workflow.all_dept_options(conn),
        "org": workflow.org_settings(conn),
        "pairs": management.summary(conn) if config.MDM_PILOTS is not None and tab == "roles" else None,
        "admins": [dict(r) for r in admin_rows],
        "transfers": _config_transfers(conn, user),
        "notifications": _config_notifications(conn),
        "delivery_block": jobs.delivery_block(conn) if tab=="notifications" else None,
        "dev_mode": config.DEV_MODE,
    })
    return render(request, "admin_config.html", ctx)


# ---------------------------------------------------------------------------
# API：/api/v1
# ---------------------------------------------------------------------------

@app.get("/api/v1/me")
def api_me(request: Request, conn=Depends(get_conn)):
    user = api_user(request, conn)
    return {
        "userid": user["userid"], "name": user["name"], "position": user["position"],
        "roles": user["roles"], "dept_ids": user["dept_ids"], "dept_id": user["dept_id"],
        "dept_name": user["dept_name"], "display": user["display"],
        **({"directory": user["directory"]} if user.get("directory") else {}),
        "leader_dept_ids": user["leader_dept_ids"], "reviewer_dept_ids": user["reviewer_dept_ids"],
        "managed_dept_ids": user["managed_dept_ids"], "is_admin": user["is_admin"], "is_exec": user["is_exec"],
        "is_exec_all": user["is_exec_all"], "is_creator": user["is_creator"], "can_create": user["can_create"],
    }


@app.post("/api/v1/files")
async def api_upload_file(request: Request, conn=Depends(get_conn),
                          file: UploadFile = File(...), purpose: str = Form(...),
                          task_id: str = Form(None), round_id: int | None = Form(None)):
    user = api_user(request, conn)
    content = await file.read()
    res = workflow.create_file(
        conn, user["userid"], file.filename or "未命名文件", content, purpose.strip(),
        task_id=task_id, content_type=file.content_type or "", round_id=round_id,
    )
    return JSONResponse(res, status_code=201)


@app.get("/api/v1/files/{file_id}")
def api_download_file(request: Request, file_id: int, conn=Depends(get_conn)):
    user = api_user(request, conn)
    f = workflow.get_file_for_user(conn, user, file_id)
    return FileResponse(
        path=f["path"], filename=f["name"],
        media_type=f["content_type"] or "application/octet-stream",
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"},
    )


@app.post("/api/v1/minutes/check-helpers")
def api_check_helpers(request: Request, conn=Depends(get_conn), payload: dict = Body(...)):
    user = api_user(request,conn)
    if not user["can_create"]:
        raise AppError(403,"FORBIDDEN","仅建单人可核对协办")
    description = workflow._clean_text(payload.get("description"),"事项描述",required=False,max_len=2000)
    return minutes.helper_analysis(conn,description)


@app.post("/api/v1/minutes/extract")
def api_minutes_extract(request: Request, conn=Depends(get_conn), payload: dict = Body(...)):
    user = api_user(request, conn)
    if not user["can_create"]:
        raise AppError(403, "FORBIDDEN", "仅战略经营部可提取会议纪要")
    try:
        file_id = int(payload.get("file_id"))
    except (TypeError, ValueError):
        raise AppError(422, "VALIDATION_ERROR", "请提供 file_id")
    f = conn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
    if not f or f["purpose"] != "minutes":
        raise AppError(404, "FILE_NOT_FOUND", "纪要文件不存在")
    authorized = workflow.get_file_for_user(conn, user, file_id)
    content = Path(authorized["path"]).read_bytes()
    try:
        text = minutes.read_text(f["name"], content)
        candidates = minutes.extract_text_candidates(conn, f["name"], text)
    except minutes.ExtractError as exc:
        raise AppError(422, "EXTRACT_FAILED", str(exc))
    note = "对照原文人工核对。可直接修改、补录或取消勾选，确认后仅派发所选事项。"
    if not candidates:
        note = "未识别到明确的待办事项，请手工录入。"
    ai = "off"
    if payload.get("assist") is True and candidates:
        from .minutes_ai import enrich
        ai = enrich(candidates)
        if ai == "done":
            note = "本地模型已辅助拟题并核对责任单位和日期，派发前请核对原文。"
        elif ai == "skip":
            note = "纪要较长，已按规则提取，请对照原文核对。"
        elif ai == "fallback":
            note = "本地模型暂不可用，已按规则提取，请核对原文。"
    return {"file_id": f["id"], "name": f["name"], "candidates": candidates, "note": note, "source_text": text, "ai": ai}


@app.post("/api/v1/drafts/{key}")
def api_save_draft(request: Request, key: str, conn=Depends(get_conn), payload: dict = Body(...)):
    return drafts.save(conn, api_user(request,conn), key, payload)


def _workflow_response(conn, result, status=200):
    # The committed outbox survives a worker restart. The timer retries delivery.
    if config.MDM_LIVE and not config.DEV_MODE:
        return JSONResponse(result, status_code=status, background=BackgroundTask(jobs.flush_outbox))
    if config.DEV_MODE:
        jobs.dispatch_pending(conn)
    return JSONResponse(result, status_code=status)


@app.post("/api/v1/tasks")
def api_create_task(request: Request, conn=Depends(get_conn), payload: dict = Body(...)):
    user = api_user(request, conn)
    res = workflow.create_task(conn, user["userid"], payload, request_id=request.headers.get("Idempotency-Key"))
    return _workflow_response(conn, res, 201)


@app.post("/api/v1/reminder-preview")
def api_schedule_preview(request: Request,conn=Depends(get_conn),payload: dict=Body(...)):
    return workflow.schedule_preview(conn,api_user(request,conn),payload)


@app.post("/api/v1/tasks/{task_id}/frequency")
def api_frequency(task_id: int,request: Request,conn=Depends(get_conn),payload: dict=Body(...)):
    return workflow.change_frequency(conn,api_user(request,conn)["userid"],task_id,payload)


@app.post("/api/v1/tasks/{task_id}/nudge")
def api_nudge(task_id: int, request: Request, conn=Depends(get_conn), payload: dict = Body(...)):
    user = api_user(request, conn)
    return _workflow_response(conn, workflow.nudge(conn, task_id, user["userid"], payload.get("version")))


@app.post("/api/v1/tasks/trial")
def api_trial(request: Request, conn=Depends(get_conn), payload: dict = Body(...)):
    from . import trial
    user = api_user(request, conn)
    if config.MDM_LIVE or config.MDM_PILOTS is None or not user["can_create"]:
        raise AppError(403, "FORBIDDEN", "仅试用建单人员可试跑")
    return trial.run(conn, payload.get("items"))


@app.post("/api/v1/tasks/batch")
def api_create_tasks_batch(request: Request, conn=Depends(get_conn), payload: dict = Body(...)):
    user = api_user(request, conn)
    if payload.get("userid",user["userid"]) != user["userid"]:
        raise AppError(403,"ACCOUNT_CHANGED","登录账号已切换，请重新打开页面")
    res = workflow.create_tasks_batch(conn, user["userid"], payload.get("items"),
                                      request_id=request.headers.get("Idempotency-Key") or payload.get("request_id"))
    return _workflow_response(conn, res, 201)


@app.get("/api/v1/tasks")
def api_list_tasks(request: Request, conn=Depends(get_conn), mine: int = 0, stage: str | None = None,
                   dept_id: int | None = None, type_id: int | None = None, bucket: str | None = None,
                   as_of: str | None = None, q: str | None = None, page: int = 1, page_size: int = 20):
    user = api_user(request, conn)
    if as_of:
        try:
            date.fromisoformat(as_of[:10])
        except ValueError:
            raise AppError(422, "VALIDATION_ERROR", "as_of 日期格式应为 YYYY-MM-DD")
    return workflow.list_tasks(conn, user, mine=bool(mine), stage=stage or None, dept_id=dept_id,
                               type_id=type_id, bucket=bucket or None, as_of=as_of or None, q=q,
                               page=page, page_size=page_size)


@app.get("/api/v1/tasks/{task_id}")
def api_task_detail(request: Request, task_id: int, conn=Depends(get_conn)):
    user = api_user(request, conn)
    return workflow.get_task_detail(conn, user, task_id)


@app.patch("/api/v1/tasks/{task_id}")
def api_amend_task(request: Request, task_id: int, conn=Depends(get_conn), payload: dict = Body(...)):
    user = api_user(request, conn)
    version = payload.get("version")
    res = workflow.apply_action(
        conn, task_id, user["userid"], action="amend", version=version,
        note=payload.get("note"), reviewer_id=payload.get("reviewer_id"), payload=payload,
    )
    return _workflow_response(conn, res)


@app.post("/api/v1/tasks/{task_id}/actions")
def api_task_action(request: Request, task_id: int, conn=Depends(get_conn), payload: dict = Body(...)):
    user = api_user(request, conn)
    action = payload.get("action")
    if not isinstance(action, str) or not action:
        raise AppError(422, "VALIDATION_ERROR", "缺少 action")
    version = payload.get("version")
    res = workflow.apply_action(
        conn, task_id, user["userid"], action=action, version=version,
        note=payload.get("note"), assignee_id=payload.get("assignee_id"),
        file_ids=payload.get("file_ids"), reviewer_id=payload.get("reviewer_id"),
        payload=payload,
    )
    return _workflow_response(conn, res)


@app.get("/api/v1/stats")
def api_stats(request: Request, conn=Depends(get_conn), as_of: str | None = None,
              dept_id: int | None = None, type_id: int | None = None):
    user = api_user(request, conn)
    if not (user["is_admin"] or user["is_exec"] or user["managed_dept_ids"]):
        raise AppError(403, "FORBIDDEN", "你没有权限查看统计分析")
    restrict = workflow.stats_scope_depts(conn, user)
    if restrict is not None and dept_id is not None and dept_id not in restrict:
        raise AppError(403, "FORBIDDEN", "你没有权限查看该部门的统计")
    as_of_date = None
    if as_of:
        try:
            as_of_date = date.fromisoformat(as_of[:10])
        except ValueError:
            raise AppError(422, "VALIDATION_ERROR", "as_of 日期格式应为 YYYY-MM-DD")
    return workflow.compute_stats(conn, as_of_date, dept_id, type_id, restrict_dept_ids=restrict)


@app.get("/api/v1/task-types")
def api_list_task_types(request: Request, conn=Depends(get_conn)):
    api_user(request, conn)
    return {"items": workflow.list_task_types(conn)}


@app.post("/api/v1/task-types")
def api_create_task_type(request: Request, conn=Depends(get_conn), payload: dict = Body(...)):
    user = api_user(request, conn)
    res = workflow.create_task_type(conn, user["userid"], payload)
    return JSONResponse(res, status_code=201)


@app.put("/api/v1/task-types/{type_id}")
def api_update_task_type(request: Request, type_id: int, conn=Depends(get_conn), payload: dict = Body(...)):
    user = api_user(request, conn)
    return workflow.update_task_type(conn, user["userid"], type_id, payload)


@app.put("/api/v1/roles/{userid}")
def api_set_roles(request: Request, userid: str, conn=Depends(get_conn), payload: dict = Body(...)):
    user = api_user(request, conn)
    return workflow.set_user_roles(conn, user["userid"], userid, payload)


@app.put("/api/v1/org-settings")
def api_update_org_settings(request: Request, conn=Depends(get_conn), payload: dict = Body(...)):
    user = api_user(request, conn)
    return workflow.update_org_settings(conn, user["userid"], payload)


@app.get("/api/v1/org")
def api_org(request: Request, conn=Depends(get_conn), dept_id: int | None = None, q: str | None = None):
    api_user(request, conn)
    return workflow.org_search(conn, dept_id, q)


@app.post("/api/v1/jobs/reminders")
def api_jobs_reminders(request: Request, conn=Depends(get_conn)):
    user = api_user(request, conn)
    if not user["is_admin"]:
        raise AppError(403, "FORBIDDEN", "仅战略经营部管理员可触发提醒任务")
    return jobs.run_reminders()


@app.post("/api/v1/jobs/sync-reviewers")
def api_jobs_sync_reviewers(request: Request, conn=Depends(get_conn), payload: dict = Body(default={})):
    user = api_user(request, conn)
    dept_id = payload.get("dept_id") if isinstance(payload, dict) else None
    res = workflow.sync_open_reviewers(conn, user["userid"], dept_id=dept_id)
    return _workflow_response(conn, res)


@app.get("/api/v1/notifications")
def api_notifications(request: Request, conn=Depends(get_conn), limit: int = 50):
    user = api_user(request, conn)
    if not user["is_admin"]:
        raise AppError(403, "FORBIDDEN", "仅战略经营部管理员可查看消息通知")
    limit = max(1, min(200, limit))
    return {"items": _config_notifications(conn, limit)}


@app.get("/pilot/{rid}")
def pilot_page(request: Request, rid: str, conn=Depends(get_conn)):
    user = page_user(request, conn)
    info = pilot.mine(conn, user["userid"])
    if not info or info["id"] != rid:
        raise AppError(403, "PILOT_BLOCKED", "该联调已结束或不在你的办理环节")
    return render(request, "pilot.html", {**base_ctx(request, user, active="home"), "p":info})


@app.post("/pilot/{rid}")
def pilot_submit(request: Request, rid: str, verb: str=Form(...), conn=Depends(get_conn)):
    user = api_user(request, conn)
    if request.headers.get("origin", config.BASE_URL) != config.BASE_URL or request.headers.get("sec-fetch-site") == "cross-site":
        raise AppError(403, "PILOT_BLOCKED", "请从联调页面提交")
    pilot.action(conn, rid, user["userid"], verb)
    return RedirectResponse("/", status_code=303, background=BackgroundTask(pilot.send_one, rid))
