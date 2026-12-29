"""应用配置。

全部配置从环境变量读取；各模块通过 ``config.XXX`` 在运行时访问，
便于测试时用 monkeypatch 覆盖（例如关闭 DEV_MODE、切换 WECOM 配置）。
"""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# 运行环境：dev（本地开发，启用模拟登录与模拟消息）/ prod（生产，关闭模拟能力）
APP_ENV = os.environ.get("APP_ENV", "dev").strip().lower()
if APP_ENV not in {"prod", "dev"}:
    raise RuntimeError("Expected APP_ENV=dev or prod")
DEV_MODE = APP_ENV == "dev"
DB_BACKEND = "sqlite" if DEV_MODE else "postgresql"
PG_TEST = None  # Only injected by pytest. No external DSN overrides.
if not DEV_MODE and not os.environ.get("APP_SECRET", "").strip():
    raise RuntimeError("Production requires APP_SECRET")

# 会话签名密钥：生产环境必须通过 APP_SECRET 设置
SECRET_KEY = os.environ.get(
    "APP_SECRET", "dev-only-secret-change-me-in-production-7f1c9a2e"
)

# 数据目录：SQLite 数据库、私有附件、模拟消息日志（不对外公开）
DATA_DIR = Path(os.environ.get("DATA_DIR", str(BASE_DIR / "data")))
DB_PATH = DATA_DIR / "app.db"
UPLOAD_DIR = DATA_DIR / "uploads"
MESSAGE_LOG_PATH = DATA_DIR / "message_log.jsonl"

# 内置示例纪要与导出目录
SAMPLES_DIR = Path(os.environ.get("SAMPLES_DIR", str(BASE_DIR / "samples")))

# 应用对外地址（用于拼出消息里的填写 / 审核 / 统计落地链接）
BASE_URL = os.environ.get("APP_BASE_URL", "http://127.0.0.1:8000").rstrip("/")

# 会话
SESSION_COOKIE = "db_session"
OAUTH_STATE_COOKIE = "db_oauth_state"
SESSION_MAX_AGE = 7 * 24 * 3600
OAUTH_STATE_MAX_AGE = 600

# 附件限制
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_MB", "20")) * 1024 * 1024
ALLOWED_UPLOAD_EXTS = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".txt", ".md", ".csv", ".png", ".jpg", ".jpeg", ".webp", ".zip",
}

# 企业微信自建应用配置（未配置时：开发环境走模拟通道，生产环境报错）
WECOM_CORP_ID = os.environ.get("WECOM_CORP_ID", "")
WECOM_AGENT_ID = os.environ.get("WECOM_AGENT_ID", "")
WECOM_SECRET = os.environ.get("WECOM_SECRET", "")
WECOM_CONTACT_SECRET = os.environ.get("WECOM_CONTACT_SECRET", "") or WECOM_SECRET
WECOM_API_BASE = os.environ.get("WECOM_API_BASE", "https://qyapi.weixin.qq.com")

# 定时提醒默认扫描粒度（说明用；实际调度由系统计划任务每 5 分钟触发）
REMINDER_SCAN_MINUTES = 5

# Missing setting keeps legacy installations unchanged. Invalid pilot settings deny access.
MDM_LIVE = os.getenv("MDM_LIVE") == "1"
MDM_PILOTS = None
if MDM_LIVE or "MDM_PILOTS" in os.environ or "MDM_BASE_URL" in os.environ:
    MDM_PILOTS = frozenset(v.strip() for v in os.getenv("MDM_PILOTS", "").split(",") if v.strip())


def pilot_allowed(userid):
    if MDM_PILOTS is None:
        return True
    return (bool(userid) and (MDM_LIVE or (len(MDM_PILOTS) == 2 and userid in MDM_PILOTS))
            and not any(ch in userid for ch in "|@,") and not any(ch.isspace() for ch in userid))
