"""生成验收截图（Playwright + Chromium）。

用法：
    1) 先启动服务：python -m uvicorn app.main:app --port 8000
    2) 另开终端：python scripts/take_screenshots.py [base_url]

截图输出到 docs/screenshots/。脚本会登录演示账号（需先执行 python -m app.db reset 生成演示数据）。
"""

from __future__ import annotations

import sqlite3
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "screenshots"
DB_PATH = ROOT / "data" / "app.db"
OUT.mkdir(parents=True, exist_ok=True)


def wait_ready() -> None:
    for _ in range(40):
        try:
            with urllib.request.urlopen(BASE + "/healthz", timeout=2) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.5)
    raise SystemExit("服务未就绪，请先启动 uvicorn：" + BASE)


def q_one(sql: str, params: tuple = ()):
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchone()
    finally:
        conn.close()


def login(ctx, userid: str) -> None:
    resp = ctx.request.post(BASE + "/login", form={"userid": userid, "next": "/"})
    if not resp.ok:
        raise RuntimeError(f"模拟登录失败：{userid} HTTP {resp.status}")


def shot(page, filename: str, wait: str | None = None, top: bool = False) -> None:
    page.wait_for_load_state("networkidle")
    if wait:
        page.wait_for_selector(wait, state="visible", timeout=8000)
    if top:
        # 页面内平滑滚动会把吸顶顶栏带到高位，整页截图前先回到顶部，避免顶栏与页头重叠
        page.wait_for_timeout(450)
        page.evaluate("window.scrollTo(0, 0)")
        page.wait_for_timeout(200)
    page.screenshot(path=str(OUT / filename), full_page=True)
    print("saved", filename)


def launch_browser(p):
    """优先用 Playwright 自带 Chromium；版本不匹配时回退到本机缓存或已安装的 Chrome。"""
    try:
        return p.chromium.launch()
    except Exception:
        pass
    cache = Path.home() / "AppData" / "Local" / "ms-playwright"
    candidates = []
    candidates += sorted(cache.glob("chromium_headless_shell-*/chrome-headless-shell-win64/chrome-headless-shell.exe"))
    candidates += sorted(cache.glob("chromium-*/chrome-win*/chrome.exe"))
    for exe in candidates:
        try:
            return p.chromium.launch(executable_path=str(exe))
        except Exception:
            continue
    return p.chromium.launch(channel="chrome")


def main() -> None:
    wait_ready()
    working_wf = q_one("SELECT id, title FROM tasks WHERE assignee_id='wangfang' AND stage='working' ORDER BY due_on LIMIT 1")
    overdue_open = q_one(
        """SELECT t.id, t.title FROM tasks t WHERE t.stage = 'working' AND t.due_on < date('now')
           AND NOT EXISTS (SELECT 1 FROM events e WHERE e.task_id = t.id AND e.id = (SELECT MAX(id) FROM events WHERE task_id = t.id) AND e.action = 'reject')
           ORDER BY t.due_on LIMIT 1"""
    )
    dept_review = q_one("SELECT id FROM tasks WHERE reviewer_id='liqiang' AND stage='dept_review' ORDER BY id LIMIT 1")
    progress_review = q_one("SELECT id FROM tasks WHERE reviewer_id='liqiang' AND stage='progress_review' ORDER BY id LIMIT 1")
    final_review = q_one("SELECT id FROM tasks WHERE stage='final_review' ORDER BY id LIMIT 1")
    closed_task = q_one("SELECT id FROM tasks WHERE stage='closed' ORDER BY id DESC LIMIT 1")

    # 生成一份临时证明文件用于演示“申请闭环”上传与文件名核对
    proof_path = OUT / "_tmp_并网受理证明.txt"
    proof_path.write_text("示例证明附件：12 月结算单核对记录（验收截图用）\n", encoding="utf-8")

    with sync_playwright() as p:
        browser = launch_browser(p)

        # ---------- 桌面端 ----------
        desk = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1, locale="zh-CN")
        page = desk.new_page()

        # 1. 模拟登录页
        page.goto(BASE + "/login")
        shot(page, "01-登录页-桌面.png")

        # 2. 经办人（王芳）首页：我的待办
        login(desk, "wangfang")
        page.goto(BASE + "/")
        shot(page, "02-首页-我的待办-桌面-王芳.png")

        # 3. 经办人填报进度（已有退回）：补充材料
        if working_wf:
            page.goto(f"{BASE}/tasks/{working_wf['id']}")
            shot(page, "03-事项详情-退回补充材料-桌面.png")
            page.goto(f"{BASE}/tasks/{working_wf['id']}/fill?mode=progress")
            shot(page, "04-日常填报进度-桌面.png")
            page.goto(f"{BASE}/tasks/{working_wf['id']}/fill?mode=close")
            page.set_input_files("#proofFile", str(proof_path))
            page.click("#uploadBtn")
            page.wait_for_selector("#proofList .proof-item", timeout=8000)
            shot(page, "05-申请闭环-上传证明附件-桌面.png")

        # 4. 负责人（李强）首页：待审核与临期
        ctx_li = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1, locale="zh-CN")
        page_li = ctx_li.new_page()
        login(ctx_li, "liqiang")
        page_li.goto(BASE + "/")
        shot(page_li, "06-首页-负责人待审-桌面-李强.png")
        if dept_review:
            page_li.goto(f"{BASE}/tasks/{dept_review['id']}/review")
            shot(page_li, "07-负责人审核闭环-桌面.png")
        if progress_review:
            page_li.goto(f"{BASE}/tasks/{progress_review['id']}/review")
            shot(page_li, "08-负责人确认进度-桌面.png")

        # 5. 战略经营部管理员（张伟）：建单、复核、台账、配置
        ctx_admin = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1, locale="zh-CN")
        page_a = ctx_admin.new_page()
        login(ctx_admin, "zhangwei")
        page_a.goto(BASE + "/tasks/new")
        page_a.click(".sample-btn >> nth=0")
        page_a.wait_for_selector(".candidate-card", timeout=15000)
        shot(page_a, "09-建单-上传纪要提取结果-桌面.png")
        page_a.click(".candidate-card [data-use] >> nth=0")
        page_a.wait_for_selector("#applyTip:not([hidden])", timeout=8000)
        shot(page_a, "10-建单-核对事项信息-桌面.png", top=True)
        if final_review:
            page_a.goto(f"{BASE}/tasks/{final_review['id']}/review")
            shot(page_a, "11-战略经营部复核销号-桌面.png")
        page_a.goto(BASE + "/ledger")
        shot(page_a, "12-督办台账-桌面.png")
        page_a.goto(BASE + "/admin/config?tab=types")
        shot(page_a, "13-配置-事项类型与提醒-桌面.png")
        page_a.goto(BASE + "/admin/config?tab=roles")
        shot(page_a, "14-配置-角色权限与转交清单-桌面.png")
        page_a.goto(BASE + "/admin/config?tab=notifications")
        shot(page_a, "15-配置-消息通知-桌面.png")
        if closed_task:
            page_a.goto(f"{BASE}/tasks/{closed_task['id']}")
            shot(page_a, "16-事项详情-已销号-桌面.png")

        # 6. 高管（冯军）看板
        ctx_exec = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1, locale="zh-CN")
        page_e = ctx_exec.new_page()
        login(ctx_exec, "fengjun")
        page_e.goto(BASE + "/stats")
        shot(page_e, "17-统计分析-高管看板-桌面.png")

        # ---------- 手机端（企微内 390px） ----------
        def mobile_ctx():
            return browser.new_context(
                viewport={"width": 390, "height": 844}, device_scale_factor=2,
                is_mobile=True, has_touch=True, locale="zh-CN",
                user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 wxwork/4.1.20",
            )

        m_wf = mobile_ctx()
        mp = m_wf.new_page()
        login(m_wf, "wangfang")
        mp.goto(BASE + "/")
        mp.wait_for_selector("#homeFilters:not([open])", state="attached", timeout=5000)
        shot(mp, "18-手机-我的待办-王芳.png")
        # 展开筛选条
        mp.click("#homeFilters .filter-toggle")
        mp.wait_for_selector("#homeFilters[open] .filter-fields", timeout=5000)
        mp.screenshot(path=str(OUT / "19-手机-我的待办-展开筛选.png"), full_page=True)
        print("saved 19-手机-我的待办-展开筛选.png")
        if working_wf:
            mp.goto(f"{BASE}/tasks/{working_wf['id']}/fill?mode=close")
            shot(mp, "20-手机-申请闭环填报.png")

        m_li = mobile_ctx()
        mli = m_li.new_page()
        login(m_li, "liqiang")
        if dept_review:
            mli.goto(f"{BASE}/tasks/{dept_review['id']}/review")
            shot(mli, "21-手机-审核详情-李强.png")
        mli.goto(BASE + "/")
        shot(mli, "22-手机-负责人待办-李强.png")

        m_ex = mobile_ctx()
        mex = m_ex.new_page()
        login(m_ex, "zhangwei")
        mex.goto(BASE + "/ledger")
        shot(mex, "23-手机-督办台账-纵向信息行.png")
        mex.goto(BASE + "/stats")
        shot(mex, "24-手机-统计分析.png")

        browser.close()

    if proof_path.exists():
        proof_path.unlink()


if __name__ == "__main__":
    main()
