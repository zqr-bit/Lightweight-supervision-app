"""北京时间工具：业务日一律按北京时间（Asia/Shanghai）计算。"""

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    TZ = ZoneInfo("Asia/Shanghai")
except ZoneInfoNotFoundError:  # Windows 精简环境缺少 tzdata 时的兜底（中国无夏令时）
    TZ = timezone(timedelta(hours=8), "Asia/Shanghai")

WEEKDAY_CN = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]


def now_bj() -> datetime:
    """当前北京时间（秒级精度，带时区）。"""
    return datetime.now(TZ).replace(microsecond=0)


def today_bj() -> date:
    return now_bj().date()


def to_iso(dt: datetime) -> str:
    """统一存为带 +08:00 偏移的 ISO 8601 字符串。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ).replace(microsecond=0).isoformat(timespec="seconds")


def parse_iso(text: str) -> datetime:
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


def iso_to_date(text: str) -> date:
    """从存储的 ISO 时间（北京时间偏移）取业务日。"""
    return date.fromisoformat(text[:10])


def parse_date(text: str) -> date:
    return date.fromisoformat(text)


def at(day: date, hhmm: str = "09:00") -> datetime:
    """把日期与 HH:MM 组合为北京时间 datetime。"""
    h, m = hhmm.split(":")
    return datetime(day.year, day.month, day.day, int(h), int(m), 0, tzinfo=TZ)


def cn_date(d: date) -> str:
    return f"{d.year}年{d.month}月{d.day}日 {WEEKDAY_CN[d.weekday()]}"


def md(d: date) -> str:
    """12-25 样式。"""
    return f"{d.month:02d}-{d.day:02d}"


def add_days(d: date, n: int) -> date:
    return d + timedelta(days=n)
