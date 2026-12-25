# 金开新能 · 经营督办（轻量级 Web 应用）

把会议纪要里的重点工作变成「有人办、有期限、有证明、有人审、能统计」的闭环事项。技术栈：Python + FastAPI + SQLite + Jinja2 + 原生 JS，无前端构建、无第三方 CDN，VS Code 本地即可运行。

## 1. 快速开始

```bash
cd 经营督办
python -m pip install -r requirements.txt

# 初始化数据库并写入演示数据（34 条事项，覆盖待指派/推进中/待确认/待审核/待复核/已销号）
python -m app.db init --seed

# 启动服务
python -m uvicorn app.main:app --reload
# 浏览器打开 http://127.0.0.1:8000
```

- 其他数据库命令：`python -m app.db reset`（清空并重写演示数据）、`python -m app.db seed`（仅补写演示数据）、`python -m app.db init`（只建表）。
- 演示环境默认 `APP_ENV=dev`，登录页提供「本地模拟登录」，任选一名成员进入即可切换角色（生产环境 `APP_ENV=prod` 自动关闭该入口，改走企业微信授权）。
- 依赖说明：会话签名用标准库 `hmac` 自实现，**不需要** `itsdangerous`。

### 演示账号（节选）

| 账号 | 角色 | 典型用途 |
| --- | --- | --- |
| `zhangwei` 张伟 | 战略经营部 · 督办管理员（admin） | 建单派发、复核销号、督办台账、统计分析、配置 |
| `fengjun` 冯军 / `songtao` 宋涛 | 高管（exec，只读全公司） | 首页待办（只读）、统计分析看板、督办台账 |
| `liqiang` 李强 | 工程管理部 · 部门负责人 | 指定经办人、确认进度、审核闭环、转交清单 |
| `wangfang` 王芳 | 工程管理部 · 经办人 | 日常填报进度、申请闭环并上传证明附件 |
| `wuqiang` 吴强 / `zhengshuang` 郑爽 等 | 其他部门负责人 / 经办人 | 部门审核、统计可见范围验证 |

完整名单以登录页为准（21 人）。另有「已停用经办人」名下遗留事项，用于演示配置页的**转交清单**。

### 常用任务命令

```bash
python -m app.jobs reminders              # 生成提醒并发送待发消息（开发环境写入 data/message_log.jsonl）
python -m app.jobs reminders --now 2026-12-28T09:00   # 指定北京时间模拟运行，便于验收提醒规则
python -m app.jobs sync-org               # 同步企业微信通讯录（需配置 WECOM_* 环境变量）
```

## 2. 目录结构

```
经营督办/
├─ app/
│  ├─ main.py          页面路由 + /api/v1 接口 + 会话/鉴权/错误处理
│  ├─ workflow.py      业务核心：状态机、权限、列表/详情/统计/提醒规则、配置项读写
│  ├─ db.py            SQLite 连接与事务、建表/种子/重置、附件存储
│  ├─ schema.sql       表结构
│  ├─ seed.py          组织机构与演示数据
│  ├─ jobs.py          提醒生成与消息派发（事务性发件箱）、通讯录同步入口
│  ├─ wecom.py         企业微信封装（OAuth / 通讯录 / 消息 / 回调占位）——未联调
│  ├─ minutes.py       会议纪要提取（本地规则演示版）——未联调正式解析服务
│  ├─ config.py        环境变量配置
│  ├─ timeutil.py      北京时间工具
│  ├─ templates/       Jinja2 模板（base / home / ledger / task_new / task_detail / task_fill / task_review / stats / admin_config / login / error）
│  └─ static/          app.css、app.js、img/logo.png、img/banner.svg
├─ data/               SQLite 数据库、私有附件、模拟消息日志（不公开，已 .gitignore）
├─ samples/            内置示例纪要（周度 / 月度）
├─ scripts/take_screenshots.py   Playwright 验收截图脚本（24 张）
├─ tests/              pytest 自动化测试（138 个用例）
└─ docs/               接口文档、待联调清单、screenshots/ 验收截图
```

## 3. 环境变量（均有默认值，可直接本地运行）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `APP_ENV` | `dev` | `prod` 关闭模拟登录、模拟消息、演示数据写入 |
| `APP_SECRET` | 开发默认值 | 会话 Cookie 签名密钥，**生产必须设置** |
| `DATA_DIR` | `./data` | 数据库、附件、消息日志目录（不对外公开） |
| `APP_BASE_URL` | `http://127.0.0.1:8000` | 拼消息里的填写 / 审核 / 统计落地链接 |
| `MAX_UPLOAD_MB` | `20` | 单个附件大小上限 |
| `SAMPLES_DIR` | `./samples` | 内置示例纪要目录 |
| `WECOM_CORP_ID` / `WECOM_AGENT_ID` / `WECOM_SECRET` | 空 | 企业微信自建应用；未配置时开发环境走模拟通道 |
| `WECOM_CONTACT_SECRET` | 同 `WECOM_SECRET` | 通讯录同步密钥（若与应用密钥不同） |
| `WECOM_API_BASE` | `https://qyapi.weixin.qq.com` | 企微 API 地址（代理/测试时可改） |

## 4. 业务与权限（实现口径）

- **流程（与开发方案一致）**：战略经营部上传会议纪要，一次提取全部待办并在清单中核对/勾选/增删后**批量总体派发** → 每条事项直接落到主办部门负责人（通讯录 `is_leader`，无需配置）→ 负责人指定经办人 → 经办人日常填报进度（负责人确认，回到推进中）→ 经办人申请闭环（必须上传证明附件）→ 部门负责人审核 → 战略经营部复核销号。**战略经营部不指定经办人**，只负责建单派发与复核销号；部门未设置唯一负责人时无法派发并提示原因。三种待审节点都可退回（必填原因），退回回到推进中；管理员更正、改派审核人或转交经办人不会清除「退回待补充」状态（更正主办部门时可同步更换经办人）。事项详情页只保留当前身份可做的日常动作（指定经办人 / 填报 / 审核 / 更正 / 作废），改派审核人只在「配置 → 转交清单」处理负责人停用等异常时使用。
- **展示状态与流程阶段分离**：`推进中 / 超期推进中 / 按时关闭 / 超期关闭 / 已作废` 由截止日、销号日与阶段推算，逾期红色、临期橙色并始终配文字，不只靠颜色。
- **权限判在后端**：按开发方案只有四种业务身份——战略经营部管理员（`admin`：建单派发、复核销号、配置）、分管高管（`exec`：只读）、主办部门负责人（通讯录 `is_leader`：指定经办人、确认进度、审核闭环）、经办人（主办部门在职成员，由负责人指定后填报）；协办部门只读。配置页只需维护管理员与分管高管两种角色（`reviewer` 角色仅保留为接口层的补充能力，界面不再提供）。可见范围与可执行动作在 `workflow.py` 统一计算；前端只按返回的 `allowed_actions` / `my_action` 渲染入口，直接输 URL 越权同样被拒（403/302）。
- **统计口径**：分母 = 统计日已到期事项（截止日 ≤ 统计日）；闭环 = 统计日前已复核销号；按时 = 销号日 ≤ 截止日；分母为 0 显示「—」；部门按主办部门归属，协办不重复计数；支持 `as_of` 回看历史。
- **提醒**：事项类型配置提醒规则（每周 / 每月 / 每 N 天、提前预警天数、逾期提醒间隔），提醒记录去重、失败退避重试，阶段推进后旧待办通知自动作废、销号或作废即停（该事项此前未发通知全部取消）；开发环境消息写入 `data/message_log.jsonl` 并在「配置 → 消息通知」中可查。待办消息按动作落到填写、审核或统计页，打开后仍由后端鉴权。企业微信通道未联调。
- **附件**：纪要仅管理员可传；证明附件仅当前经办人可传且绑定事项；下载走后端鉴权，响应带 `X-Content-Type-Options: nosniff`，存储路径防穿越。

## 5. 视觉设计说明

按开发包原型重做视觉，业务信息架构与办理动作保持不变：

- **定位**：沿用原型配色与品牌素材。白色顶栏左侧放金开新能标志和「经营督办」，中间导航按权限显示，右侧显示部门与岗位。
- **配色**：底色 `#F6F8F8`、白内容区、标题 `#123453`、主操作 `#006F9E`、辅助文字 `#527284`、分隔线 `#D3E1E6`；逾期 `#B42318`、临期 `#A25A06`、按时 `#1B7F4B`，并始终配文字。
- **字体与形状**：优先微软雅黑；细线分组、小圆角、轻阴影。避免大面积渐变卡片和装饰性图标。
- **横幅**：浅色风光电横幅，左侧放页面标题和一句真实摘要；移动端缩短横幅。
- **首页**：筛选条在横幅下方；左侧事项列表按「逾期优先、再按截止日」排列，每行标题、期限和一个明确主按钮；右侧「近期截止 / 退回提醒」。
- **审核与详情**：审核页左侧说明、证明与动作，右侧历次办理记录。
- **移动端（390px 企微内）**：顶栏两行、横幅缩短、待办在提醒之前、筛选默认折叠、主按钮 44px 以上、台账表格转纵向信息行。
- **保留的契约**：所有路由、查询参数、表单字段名与顺序、元素 id、`window.DB` 接口、`data-*` 钩子、权限与数据口径均未改动；原型中要求去掉的档案库、项目选择、加签、演示步骤、底部教学说明保持不出现。
- 品牌素材直接使用开发包提供的 `金开新能标志.png`、`风光电横幅.svg`（已转为 `app/static/img/logo.png`、`banner.svg`），开发包原始资料未改动。

## 6. 测试与验收

```bash
python -m pytest -q        # 含库约束迁移、改派/更正/作废、分管高管、纪要字段别名与体验路径
```

| 测试文件 | 覆盖内容 |
| --- | --- |
| `tests/test_workflow.py` | 状态机流转、退回必填、转交条件、权限与可见范围、审核人解析 |
| `tests/test_admin_actions.py` | 管理员权限边界（不可代派）、改派审核人、更正/作废、分管高管、详情提交时间 |
| `tests/test_schema_migrate.py` | 旧库清洗后补齐外键与 CHECK |
| `tests/test_db_cli.py` | `grant-admin` 授予首位管理员（幂等，不存在/停用成员拒绝） |
| `tests/test_linux_deploy_script.py` | 部署脚本 env 合并：升级保留企微/域名/自定义端口，只强制 `APP_ENV=prod` |
| `tests/test_frontend_interaction.py` | 建单步骤、中文文件选择控件、统计日说明、移动端主按钮 |
| `tests/test_stats.py` | 统计口径（到期/闭环/按时/超期/未到期）、as_of 回看、部门归属不重复、可见范围 |
| `tests/test_reminders.py` | 周期规则校验、去重、失败退避、销号停发、消息通知 |
| `tests/test_notification_links.py` | 待办消息按动作落到填写 / 审核 / 统计页，登录后仍由后端鉴权 |
| `tests/test_files.py` | 上传类型/大小限制、越权下载、附件归属与复用校验 |
| `tests/test_minutes.py` | 纪要提取规则（周度 / 月度 / PDF / 失败场景） |
| `tests/test_auth.py` | 模拟登录开关、会话签名与篡改、OAuth state、安全响应头、越权跳转 |
| `tests/test_api_pages.py` | 各角色页面矩阵、接口建单到销号全流程、版本冲突/阶段冲突、配置与组织接口 |
| `tests/test_batch_dispatch.py` | 一次纪要批量派发：单事务建多单、逐条编号与审核人、协办与通知、任一不合法整批回滚、权限与页面入口 |
| `tests/test_full_closure.py` | 全分支闭环审计：7 阶段 × 6 角色动作矩阵与拒绝顺序、主流程与退回/作废/转交/更正/改派闭环、通知过期与终态取消、统计台账首页一致性、页面与 API 端到端 |
| `tests/test_ux_paths.py` | 建单入口、待指派归属（归主办部门负责人，非管理员）、退回后填报模式、空态提示与退出登录 |

验收截图（24 张，`docs/screenshots/`）：

```bash
# 终端 1
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
# 终端 2（需先 python -m app.db reset，脚本会自动模拟登录并上传临时附件）
python scripts/take_screenshots.py
```

重点查看：`02-首页-我的待办-桌面-王芳.png`、`06-首页-负责人待审-桌面-李强.png`、`07-负责人审核闭环-桌面.png`、`11-战略经营部复核销号-桌面.png`、`17-统计分析-高管看板-桌面.png`、`18-手机-我的待办-王芳.png`、`21-手机-审核详情-李强.png`、`23-手机-督办台账-纵向信息行.png`。

## 7. 文档与待联调

- 接口文档：`docs/接口文档.md`（页面路由、`/api/v1` 全部接口、状态机动作、错误码）。
- 待联调清单：`docs/待联调清单.md`（企微 OAuth/通讯录/消息/回调、纪要解析服务、定时任务、HTTPS 与密钥、数据备份等，均已在代码中标记）。

## 8. Linux 迁移（单脚本）

默认安装到 `/opt/duban`，只监听 `127.0.0.1:8000`。先做 dry-run，确认检查通过后再安装。安装目录若已存在且非空，必须加 `--upgrade`。脚本不会改安装目录以外的文件，也不会改 systemd / nginx / 系统账号。

从源码检查：

```bash
bash scripts/linux-migrate.sh --dry-run
```

生成可上传一次的自解包文件：

```bash
bash scripts/linux-migrate.sh --pack
```

在目标机上先检查、再安装：

```bash
bash scripts/duban-deploy-v1.0.0.sh --dry-run
bash scripts/duban-deploy-v1.0.0.sh
```

Linux 安装以 `APP_ENV=prod` 运行，不写入演示数据，并关闭无密码模拟登录。本地开发仍按上文默认 `APP_ENV=dev`。公网域名和企业微信密钥尚未配置时，`APP_BASE_URL`、`WECOM_*` 保持未设置。企业微信登录要等域名和密钥配好后才可用。升级会写入新的版本目录并保留上一版本，检查失败时回滚。

安装后的配置与运维（`/opt/duban` 下）：

| 操作 | 命令 / 位置 |
| --- | --- |
| 运行配置 | 编辑 `/opt/duban/env`（`APP_BASE_URL`、`WECOM_*`、`MAX_UPLOAD_MB` 等），重启 `bin/stop.sh && bin/start.sh` 生效 |
| 管理命令 | `bin/run.sh app.jobs sync-org`、`bin/run.sh app.jobs reminders`、`bin/run.sh app.db grant-admin <userid>`（自动读取 env、定位当前版本目录，以 `APP_ENV=prod` 执行） |
| 首次授权首位管理员 | 配置企微并 `bin/run.sh app.jobs sync-org` 同步通讯录后，执行 `bin/run.sh app.db grant-admin <企微userid>`；之后由该管理员在「配置 → 人员权限」维护管理员与分管高管 |
| 升级 | 上传新自解包脚本，`--upgrade` 安装：写入新的 `releases/<版本-时间戳>` 目录并保留上一版本；健康检查或站点检查失败时自动切回上一版本并重启旧服务。已有 `env` 中的企微密钥、域名、自定义端口等配置会保留，仅强制 `APP_ENV=prod` |
