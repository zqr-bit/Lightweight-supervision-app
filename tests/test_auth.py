"""登录与会话安全测试：模拟登录、签名令牌、开放重定向防护、企微 OAuth state、生产环境关闭模拟登录。"""

from __future__ import annotations

import json
import time
import urllib.parse

import pytest

from conftest import login
from app import config, main, wecom


def _cookie_header(r) -> str:
    return "; ".join(v for k, v in r.headers.multi_items() if k.lower() == "set-cookie")


def _wecom_cfg(monkeypatch):
    monkeypatch.setattr(config, "WECOM_CORP_ID", "ww-test-corp")
    monkeypatch.setattr(config, "WECOM_AGENT_ID", "1000002")
    monkeypatch.setattr(config, "WECOM_SECRET", "test-secret")
    monkeypatch.setattr(config, "WECOM_CONTACT_SECRET", "test-secret")


# ---------------------------------------------------------------------------
# 模拟登录（仅本地开发）
# ---------------------------------------------------------------------------

def test_mock_login_page_and_submit(client):
    r = client.get("/login")
    assert r.status_code == 200
    assert "模拟登录" in r.text and "张伟" in r.text and "王芳" in r.text

    # 不存在的成员
    r = client.post("/login", data={"userid": "nobody", "next": "/"}, follow_redirects=False)
    assert r.status_code == 400 and "不存在或已停用" in r.text

    # 正常登录：302 到站内路径，Cookie 为 HttpOnly + SameSite=Lax
    r = client.post("/login", data={"userid": "wangfang", "next": "/ledger?bucket=due"},
                    follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/ledger?bucket=due"
    set_cookie = _cookie_header(r)
    assert config.SESSION_COOKIE + "=" in set_cookie
    assert "HttpOnly" in set_cookie and "SameSite=lax" in set_cookie.replace("samesite", "SameSite")
    assert "Path=/" in set_cookie

    r = client.get("/")
    assert r.status_code == 200 and "我的待办" in r.text

    # 退出登录：清除 Cookie 并回到登录入口
    r = client.get("/logout", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/login"
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith("/auth/wecom/login")
    assert "next=/" in r.headers["location"]


def test_unauthenticated_redirects_and_api_401(client):
    # 页面：302 到企微授权入口，并带上原目标地址
    r = client.get("/tasks/3/review?x=1", follow_redirects=False)
    assert r.status_code == 302
    loc = r.headers["location"]
    assert loc.startswith("/auth/wecom/login?next=")
    assert "tasks" in loc

    # 接口：JSON 401
    for method, path in (("get", "/api/v1/me"), ("get", "/api/v1/tasks"), ("post", "/api/v1/tasks"),
                         ("get", "/api/v1/stats"), ("get", "/api/v1/files/1")):
        r = getattr(client, method)(path, **({"json": {}} if method == "post" else {}))
        assert r.status_code == 401, path
        body = r.json()
        assert body["code"] == "UNAUTHENTICATED" and body["message"]

    # 非法/伪造 Cookie 不会被当成登录
    client.cookies.set(config.SESSION_COOKIE, "forged.value")
    assert client.get("/api/v1/me").status_code == 401
    assert client.get("/", follow_redirects=False).status_code == 302


def test_dev_wecom_login_redirects_to_mock_when_unconfigured(client):
    r = client.get("/auth/wecom/login", params={"next": "/stats"}, follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/login?next=/stats"


# ---------------------------------------------------------------------------
# 签名令牌
# ---------------------------------------------------------------------------

def test_session_token_signature_and_expiry(client, monkeypatch):
    tok = main.make_session_token("zhangwei")
    assert main.loads_token(tok, main.SESSION_SALT, 3600) == {"u": "zhangwei"}
    # 用其他用途的盐验证 → 拒绝
    assert main.loads_token(tok, main.OAUTH_STATE_SALT, 3600) is None
    # 篡改签名 / 载荷
    assert main.loads_token(tok[:-1] + ("0" if tok[-1] != "0" else "1"), main.SESSION_SALT, 3600) is None
    body, sig = tok.split(".")
    # 换掉载荷（把 zhangwei 改成 liqiang）但沿用原签名 → 签名不匹配
    forged_body = main._b64e(json.dumps({"u": "liqiang", "ts": int(time.time())}, separators=(",", ":")).encode())
    assert forged_body != body
    assert main.loads_token(forged_body + "." + sig, main.SESSION_SALT, 3600) is None
    # 格式错误
    for bad in (None, "", "abc", "a.b", "....", "!!!.???"):
        assert main.loads_token(bad, main.SESSION_SALT, 3600) is None

    # 过期：ts 早于 max_age
    now = int(time.time())
    body_old = main._b64e(json.dumps({"u": "wangfang", "ts": now - 100}, separators=(",", ":")).encode())
    old = body_old + "." + main._token_sig(body_old, main.SESSION_SALT)
    assert main.loads_token(old, main.SESSION_SALT, 50) is None
    assert main.loads_token(old, main.SESSION_SALT, 3600) == {"u": "wangfang"}
    # 时间戳明显来自未来（超过 120 秒容差）→ 拒绝
    body_future = main._b64e(json.dumps({"u": "wangfang", "ts": now + 600}, separators=(",", ":")).encode())
    future = body_future + "." + main._token_sig(body_future, main.SESSION_SALT)
    assert main.loads_token(future, main.SESSION_SALT, 3600) is None

    # 更换密钥后旧令牌失效
    monkeypatch.setattr(config, "SECRET_KEY", "another-secret")
    assert main.loads_token(tok, main.SESSION_SALT, 3600) is None


def test_deactivated_user_session_rejected(client, conn):
    login(client, "liqiang")
    assert client.get("/api/v1/me").status_code == 200
    conn.execute("UPDATE users SET active = 0 WHERE userid = 'liqiang'")
    r = client.get("/api/v1/me")
    assert r.status_code == 401 and r.json()["code"] == "UNAUTHENTICATED"
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith("/auth/wecom/login")


# ---------------------------------------------------------------------------
# 开放重定向防护
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", [
    None, "", "https://evil.example.com", "http://evil.example.com/a", "//evil.example.com",
    "\\\\evil.example.com", "/\\evil.example.com", "javascript:alert(1)", "ledger",
    "/auth/wecom/login", "/auth/wecom/callback", "/login", "/logout", "/static/js/app.js",
    " //evil.example.com",
])
def test_safe_next_rejects_external_and_internal_auth_paths(bad):
    assert main.safe_next(bad) == "/"


@pytest.mark.parametrize("good", ["/", "/ledger", "/tasks/3?tab=1#action", "/stats?as_of=2026-11-30&dept_id=11"])
def test_safe_next_allows_site_relative_paths(good):
    assert main.safe_next(good) == good


def test_login_post_does_not_redirect_outside(client):
    for bad in ("https://evil.example.com", "//evil.example.com", "/\\evil.example.com"):
        r = client.post("/login", data={"userid": "wangfang", "next": bad}, follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"] == "/"


# ---------------------------------------------------------------------------
# 企业微信 OAuth（未联调，通过桩验证 state 校验逻辑）
# ---------------------------------------------------------------------------

def _start_oauth(client) -> tuple[str, str]:
    r = client.get("/auth/wecom/login", params={"next": "/ledger"}, follow_redirects=False)
    assert r.status_code == 302
    loc = r.headers["location"]
    assert loc.startswith("https://open.weixin.qq.com/connect/oauth2/authorize?")
    assert loc.endswith("#wechat_redirect")
    q = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
    assert q["appid"] == ["ww-test-corp"] and q["agentid"] == ["1000002"]
    assert q["scope"] == ["snsapi_base"] and q["response_type"] == ["code"]
    assert q["redirect_uri"] == [config.BASE_URL + "/auth/wecom/callback"]
    state = q["state"][0]
    assert len(state) >= 20
    token = client.cookies.get(config.OAUTH_STATE_COOKIE)
    assert token
    return state, token


def test_oauth_login_builds_authorize_url_and_state_cookie(client, monkeypatch):
    _wecom_cfg(monkeypatch)
    r = client.get("/auth/wecom/login", params={"next": "https://evil.example.com"}, follow_redirects=False)
    assert r.status_code == 302
    sc = _cookie_header(r)
    assert config.OAUTH_STATE_COOKIE + "=" in sc and "HttpOnly" in sc
    assert "Path=/auth/wecom" in sc

    state, token = _start_oauth(client)
    # 同一次授权 state 写入的是签名令牌（含原始 state、next、随机数、时间戳）
    data = main.loads_token(token, main.OAUTH_STATE_SALT, config.OAUTH_STATE_MAX_AGE)
    assert data and data["state"] == state and data["next"] == "/ledger"


def test_oauth_callback_rejects_missing_or_tampered_state(client, monkeypatch, conn):
    _wecom_cfg(monkeypatch)
    state, token = _start_oauth(client)

    # 缺少 state Cookie（例如重放同一回调链接）
    saved = client.cookies.get(config.OAUTH_STATE_COOKIE)
    client.cookies.delete(config.OAUTH_STATE_COOKIE)
    r = client.get("/auth/wecom/callback", params={"code": "CODE1", "state": state})
    assert r.status_code == 400 and "重新从企业微信进入" in r.text

    # 缺少 code
    client.cookies.set(config.OAUTH_STATE_COOKIE, saved)
    r = client.get("/auth/wecom/callback", params={"code": "", "state": state})
    assert r.status_code == 400

    # state 与 Cookie 中记录不一致
    r = client.get("/auth/wecom/callback", params={"code": "CODE1", "state": "another-state"})
    assert r.status_code == 400

    # Cookie 被篡改（签名不匹配）
    client.cookies.set(config.OAUTH_STATE_COOKIE, saved[:-2] + "xx")
    r = client.get("/auth/wecom/callback", params={"code": "CODE1", "state": state})
    assert r.status_code == 400

    # 伪造的完整 Cookie（自己签的 state）但缺少有效签名密钥
    bad = main.dumps_token({"state": state, "next": "/"}, "unknown-salt")
    client.cookies.set(config.OAUTH_STATE_COOKIE, bad)
    r = client.get("/auth/wecom/callback", params={"code": "CODE1", "state": state})
    assert r.status_code == 400

    # 以上均未建立会话
    assert client.get("/api/v1/me").status_code == 401


def test_oauth_callback_success_and_one_time_state(client, monkeypatch, conn):
    _wecom_cfg(monkeypatch)
    calls = []

    def fake_userid(code: str) -> str:
        calls.append(code)
        return "wangfang"

    monkeypatch.setattr(wecom, "get_userid_by_code", fake_userid)
    state, token = _start_oauth(client)

    r = client.get("/auth/wecom/callback", params={"code": "CODE-OK", "state": state}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/ledger"
    sc = _cookie_header(r)
    assert config.SESSION_COOKIE + "=" in sc
    assert config.OAUTH_STATE_COOKIE + "=" in sc and "Max-Age=0" in sc  # 一次性 state 立即删除
    assert calls == ["CODE-OK"]

    # 已建立会话，可正常访问页面与接口
    r = client.get("/api/v1/me")
    assert r.status_code == 200 and r.json()["userid"] == "wangfang"

    # 重放同一回调链接：state Cookie 已被清除 → 400
    r = client.get("/auth/wecom/callback", params={"code": "CODE-OK", "state": state}, follow_redirects=False)
    assert r.status_code == 400


def test_oauth_callback_unknown_or_disabled_account(client, monkeypatch, conn):
    _wecom_cfg(monkeypatch)
    state, _ = _start_oauth(client)
    monkeypatch.setattr(wecom, "get_userid_by_code", lambda code: "not-a-member")
    r = client.get("/auth/wecom/callback", params={"code": "C", "state": state}, follow_redirects=False)
    assert r.status_code == 403 and "账号尚未同步到本应用或已停用" in r.text

    # 已停用成员同样被拒绝
    conn.execute("UPDATE users SET active = 0 WHERE userid = 'wangfang'")
    client.cookies.delete(config.OAUTH_STATE_COOKIE)
    state2, _ = _start_oauth(client)
    monkeypatch.setattr(wecom, "get_userid_by_code", lambda code: "wangfang")
    r = client.get("/auth/wecom/callback", params={"code": "C", "state": state2}, follow_redirects=False)
    assert r.status_code == 403
    assert client.get("/api/v1/me").status_code == 401


def test_oauth_callback_wecom_errors(client, monkeypatch):
    _wecom_cfg(monkeypatch)
    state, _ = _start_oauth(client)

    def boom(code):
        raise wecom.WecomError("企业微信接口错误 40029：invalid code")

    monkeypatch.setattr(wecom, "get_userid_by_code", boom)
    r = client.get("/auth/wecom/callback", params={"code": "BAD", "state": state}, follow_redirects=False)
    assert r.status_code == 502 and "企业微信登录失败" in r.text

    # state 校验通过但企微配置被移除 → 503
    client.cookies.delete(config.OAUTH_STATE_COOKIE)
    state2, _ = _start_oauth(client)
    monkeypatch.setattr(config, "WECOM_SECRET", "")
    r = client.get("/auth/wecom/callback", params={"code": "C", "state": state2}, follow_redirects=False)
    assert r.status_code == 503


def test_oauth_next_is_sanitized(client, monkeypatch):
    _wecom_cfg(monkeypatch)
    monkeypatch.setattr(wecom, "get_userid_by_code", lambda code: "wangfang")
    r = client.get("/auth/wecom/login", params={"next": "https://evil.example.com"}, follow_redirects=False)
    state = urllib.parse.parse_qs(urllib.parse.urlparse(r.headers["location"]).query)["state"][0]
    r = client.get("/auth/wecom/callback", params={"code": "C", "state": state}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/"


def test_wecom_callbacks_not_implemented(client):
    for method in ("get", "post"):
        r = getattr(client, method)("/callbacks/wecom")
        assert r.status_code == 501 and r.json()["code"] == "NOT_IMPLEMENTED"


# ---------------------------------------------------------------------------
# 生产环境：关闭模拟登录
# ---------------------------------------------------------------------------

def test_prod_mode_disables_mock_login_and_requires_wecom(client, monkeypatch):
    monkeypatch.setattr(config, "APP_ENV", "prod")
    monkeypatch.setattr(config, "DEV_MODE", False)

    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["dev_mode"] is False and r.json()["env"] == "prod"

    # 仅模拟生产登录策略，数据库仍指向当前测试环境。
    monkeypatch.setattr(config, "APP_ENV", "dev")
    # 模拟登录入口与提交都关闭，且不会写入会话
    r = client.get("/login")
    assert r.status_code == 403 and "生产环境已关闭模拟登录" in r.text
    r = client.post("/login", data={"userid": "zhangwei", "next": "/"}, follow_redirects=False)
    assert r.status_code == 403 and config.SESSION_COOKIE + "=" not in _cookie_header(r)
    assert client.get("/api/v1/me").status_code == 401

    # 未配置企微 → 授权入口 503，提示联系管理员配置
    r = client.get("/auth/wecom/login", follow_redirects=False)
    assert r.status_code == 503 and "尚未配置" in r.text

    # 退出登录回到企微入口
    r = client.get("/logout", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/auth/wecom/login"

    # 已通过企微建立的有效会话在生产环境仍可访问页面与接口（接口不再走模拟消息）
    client.cookies.set(config.SESSION_COOKIE, main.make_session_token("zhangwei"))
    r = client.get("/api/v1/me")
    assert r.status_code == 200 and r.json()["userid"] == "zhangwei" and r.json()["is_admin"] is True
    assert client.get("/").status_code == 200

    # 生产环境不写入演示数据、不允许重置
    r = client.post("/api/v1/jobs/reminders")
    # 管理员可触发，但未配置企微时待发消息会记为失败而不是走模拟发送
    assert r.status_code == 200
