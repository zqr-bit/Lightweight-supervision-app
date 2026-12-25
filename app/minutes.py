"""会议纪要待办事项提取（本地规则版）。

说明：本模块用可解释的规则从会议纪要文本中提取候选项（标题、描述、来源日期、
主协办部门建议、建议截止日、原文位置），供战略经营部人工核对后逐条建单。
生产版可在此处替换为大模型 / 正式纪要解析服务，接口保持不变：
    extract_candidates(conn, filename, content) -> list[dict]
"""

from __future__ import annotations

import calendar
import io
import re
import zipfile
from datetime import date

from . import db


class ExtractError(Exception):
    pass


# 部门常用简称 → 标准部门名（用于匹配纪要口语化表述）
DEPT_ALIASES = {
    "战略经营部": ["战略经营部", "战略部"],
    "工程管理部": ["工程管理部", "工程部"],
    "电力营销部": ["电力营销部", "营销部"],
    "财务资产部": ["财务资产部", "财务部"],
    "安全监察部": ["安全监察部", "安监部"],
    "生产技术部": ["生产技术部", "生技部"],
    "综合管理部": ["综合管理部", "综合部"],
    "投资发展部": ["投资发展部", "投资部"],
}

ACTION_KEYWORDS = (
    "完成", "推进", "提交", "落实", "梳理", "开展", "制定", "整改", "编制", "上报",
    "启动", "组织", "加强", "确保", "做好", "对接", "复核", "排查", "签订", "起草",
    "修订", "验收", "评审", "分析", "预测", "申报", "对账", "办理", "跟进", "归档",
)

_NUM_ITEM_RE = re.compile(
    r"^\s*(?:\d{1,2}\s*[\.、．\)]|[（(]\s*\d{1,2}\s*[）)]|[一二三四五六七八九十]+\s*[、.．]|[-•●·*]\s*)\s*(.+?)\s*$"
)
_HEADING_RE = re.compile(r"^\s*(?:[一二三四五六七八九十]+[、.．]|第[一二三四五六七八九十]+[部分章节])\s*\S{0,20}$")
_DATE_CN_RE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_DATE_ISO_RE = re.compile(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})")
_MD_RE = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_MONTH_END_RE = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*底")


# ---------------------------------------------------------------------------
# 文本读取
# ---------------------------------------------------------------------------

def _decode_text(content: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "utf-16"):
        try:
            return content.decode(enc)
        except (UnicodeDecodeError, UnicodeError):
            continue
    return content.decode("utf-8", errors="ignore")


def _read_docx(content: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            xml = z.read("word/document.xml").decode("utf-8", errors="ignore")
    except (zipfile.BadZipFile, KeyError) as exc:
        raise ExtractError(f"Word 文件解析失败：{exc}")
    body = xml.split("<w:body>")[1].split("</w:body>")[0] if "<w:body>" in xml else xml
    lines: list[str] = []
    for p in re.findall(r"<w:p[ >].*?</w:p>", body, flags=re.S):
        texts = re.findall(r"<w:t(?: [^>]*)?>(.*?)</w:t>", p, flags=re.S)
        text = "".join(texts).strip()
        if text:
            lines.append(text)
    return "\n".join(lines)


def _read_pdf(content: bytes) -> str:
    try:
        from pypdf import PdfReader
    except ImportError:
        raise ExtractError("当前环境未安装 PDF 解析组件 pypdf，请手工录入或安装 pypdf 后重试")
    try:
        reader = PdfReader(io.BytesIO(content))
        pages = [(page.extract_text() or "") for page in reader.pages]
    except Exception as exc:  # pypdf 抛出的异常类型较多，统一提示
        raise ExtractError(f"PDF 文件解析失败：{exc}")
    return "\n".join(pages)


def read_text(filename: str, content: bytes) -> str:
    ext = ("." + filename.rsplit(".", 1)[1].lower()) if "." in filename else ""
    if ext == ".docx":
        return _read_docx(content)
    if ext == ".pdf":
        return _read_pdf(content)
    if ext in (".txt", ".md", ".csv", ""):
        return _decode_text(content)
    if ext == ".doc":
        raise ExtractError("暂不支持旧版 .doc 二进制格式，请另存为 .docx 或 PDF 后上传")
    if ext == ".xlsx":
        raise ExtractError("暂不支持从 Excel 提取纪要，请上传 Word、PDF 或文本纪要")
    return _decode_text(content)


# ---------------------------------------------------------------------------
# 字段解析
# ---------------------------------------------------------------------------

def _valid(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def parse_meeting_date(text: str) -> date | None:
    """优先从“会议时间/日期”所在行解析，其次全文查找。"""
    lines = text.splitlines()
    for line in lines:
        if ("会议时间" in line or "会议日期" in line or "时间：" in line or "时间:" in line):
            d = _first_date_in(line)
            if d:
                return d
    return _first_date_in(text)


def _first_date_in(text: str) -> date | None:
    for regex in (_DATE_CN_RE, _DATE_ISO_RE):
        m = regex.search(text)
        if m:
            d = _valid(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            if d:
                return d
    return None


def parse_deadline(text: str, meeting_date: date | None) -> date | None:
    """从待办句中解析“X 年 X 月 X 日前”“X 月 X 日前”“X 月底前”等截止日期。"""
    m = _DATE_CN_RE.search(text) or _DATE_ISO_RE.search(text)
    if m:
        return _valid(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    base_year = meeting_date.year if meeting_date else date.today().year
    base_month = meeting_date.month if meeting_date else 12
    m = _MD_RE.search(text)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        if not 1 <= month <= 12:
            return None
        year = base_year + 1 if month < base_month else base_year
        return _valid(year, month, day)
    m = _MONTH_END_RE.search(text)
    if m:
        month = int(m.group(1))
        if not 1 <= month <= 12:
            return None
        year = base_year + 1 if month < base_month else base_year
        last = calendar.monthrange(year, month)[1]
        return date(year, month, last)
    return None


def _load_dept_lookup(conn) -> tuple[list[tuple[str, int, str]], dict[int, dict]]:
    rows = conn.execute(
        "SELECT dept_id, name, sort FROM departments WHERE active = 1 AND dept_id != 1 ORDER BY sort, dept_id"
    ).fetchall()
    lookup: list[tuple[str, int, str]] = []
    by_id: dict[int, dict] = {}
    for r in rows:
        by_id[r["dept_id"]] = dict(r)
        aliases = set(DEPT_ALIASES.get(r["name"], [r["name"]])) | {r["name"]}
        for alias in aliases:
            lookup.append((alias, r["dept_id"], r["name"]))
    lookup.sort(key=lambda x: -len(x[0]))
    return lookup, by_id


def _find_depts(text: str, lookup: list[tuple[str, int, str]]) -> list[dict]:
    occupied = [False] * len(text)
    hits: list[dict] = []
    for alias, dept_id, name in lookup:
        for m in re.finditer(re.escape(alias), text):
            if any(occupied[m.start():m.end()]):
                continue
            for i in range(m.start(), m.end()):
                occupied[i] = True
            hits.append({"start": m.start(), "end": m.end(), "dept_id": dept_id, "name": name})
    hits.sort(key=lambda h: h["start"])
    return hits


def detect_owner_helpers(text: str, hits: list[dict], dept_by_id: dict[int, dict]) -> tuple[int | None, list[int]]:
    """按分句判断主协办：X 牵头/负责 → 主办；X 配合/协办/协同 → 协办。"""
    if not hits:
        return None, []
    owner_id: int | None = None
    helpers: list[int] = []
    clauses = [(m.group(0), m.start(), m.end()) for m in re.finditer(r"[^，,。；;！!]+", text)]
    for clause, cs, ce in clauses:
        clause_hits = [h for h in hits if cs <= h["start"] < ce]
        if not clause_hits:
            continue
        is_owner_kw = any(k in clause for k in ("牵头", "负责", "主办", "主责"))
        is_helper_kw = any(k in clause for k in ("配合", "协办", "协同", "协助"))
        if is_owner_kw and owner_id is None:
            owner_id = clause_hits[0]["dept_id"]
            helpers.extend(h["dept_id"] for h in clause_hits[1:])
        else:
            helpers.extend(h["dept_id"] for h in clause_hits)
    if owner_id is None:
        owner_id = hits[0]["dept_id"]
        helpers.extend(h["dept_id"] for h in hits[1:])
    uniq_helpers = []
    for hid in helpers:
        if hid != owner_id and hid not in uniq_helpers and hid in dept_by_id:
            uniq_helpers.append(hid)
    uniq_helpers.sort(key=lambda d: (dept_by_id[d]["sort"], d))
    return owner_id, uniq_helpers


def suggest_type(text: str, source_name: str, type_ids: dict[str, int]) -> tuple[int | None, str]:
    """根据纪要名称（优先）与待办句内容关键词建议事项类型。"""
    name = ""
    if "挂牌" in source_name or "督办" in source_name:
        name = "挂牌"
    elif "周" in source_name:
        name = "周度"
    elif "月度" in source_name:
        name = "月度"
    elif "年度" in source_name:
        name = "年度专项"
    if not name:
        if "挂牌" in text or "督办" in text:
            name = "挂牌"
        elif "周度" in text or "本周" in text or "下周" in text or "每周" in text:
            name = "周度"
        elif "年度" in text or "全年" in text or "专项" in text:
            name = "年度专项"
        elif "月度" in text or "本月" in text or "当月" in text:
            name = "月度"
        else:
            name = "月度"
    if name in type_ids:
        return type_ids[name], name
    for fallback in ("月度", "周度"):
        if fallback in type_ids:
            return type_ids[fallback], fallback
    if type_ids:
        first = next(iter(type_ids.items()))
        return first[1], first[0]
    return None, name


def derive_title(text: str) -> str:
    """从待办句中提炼简洁标题（去掉责任分句、时间状语）。"""
    parts = [p.strip() for p in re.split(r"[，,；;。]", text) if p.strip()]
    cleaned: list[str] = []
    for p in parts:
        if re.fullmatch(r".{0,20}(牵头|负责|主办|主责|配合|协办|协同|协助)$", p):
            continue
        p2 = p
        m = re.search(r"前(.*)$", p)
        if m and re.search(r"(\d|年|月|日|底)", p[: m.start()]) and len(m.group(1).strip()) >= 4:
            p2 = m.group(1).strip()
        p2 = re.sub(r"^(于|在)?\s*\d{1,4}\s*年.*?[前底]", "", p2).strip()
        p2 = re.sub(r"^(于|在)?\s*\d{1,2}\s*月.*?[前底]", "", p2).strip()
        p2 = re.sub(r"^(并|同时|请|要|应|需|务必)+", "", p2).strip()
        if len(p2) >= 4:
            cleaned.append(p2)
    if not cleaned:
        return text[:28].rstrip("，,。；;")
    title = cleaned[0]
    if len(title) < 8 and len(cleaned) > 1 and len(title) + len(cleaned[1]) <= 30:
        title = title + "，" + cleaned[1]
    title = title[:30].rstrip("，,。；;")
    return title or text[:28]


def _strip_number_prefix(text: str) -> str:
    text = text.strip()
    text = re.sub(r"^(?:\d{1,2}\s*[\.、．\)]|[（(]\s*\d{1,2}\s*[）)]|[一二三四五六七八九十]+\s*[、.．]|[-•●·*])\s*", "", text)
    return text.strip()


def _split_items(text: str) -> list[tuple[int, str]]:
    """返回 [(起始行号(1-based), 待办句文本)]。"""
    lines = text.splitlines()
    items: list[tuple[int, list[str]]] = []
    current: list[str] | None = None
    cur_line = 0
    for idx, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line:
            continue
        m = _NUM_ITEM_RE.match(line)
        if m:
            body = m.group(1).strip()
            if _HEADING_RE.match(line) and len(body) <= 20 and not any(k in body for k in ACTION_KEYWORDS):
                current = None
                continue
            current = [body]
            cur_line = idx
            items.append((cur_line, current))
            continue
        if current is not None and not _HEADING_RE.match(line) and not line.endswith("："):
            # 折行续写：接到上一条待办
            current.append(line)
        else:
            current = None
    out: list[tuple[int, str]] = []
    for ln, chunk in items:
        sentence = "".join(chunk).strip()
        if len(sentence) >= 8:
            out.append((ln, sentence))
    if out:
        return out
    # 兜底：无编号的纪要，按句筛选含动作词与部门的句子
    sentences = re.split(r"(?<=[。；;])", text)
    offset_line = 1
    for s in sentences:
        s = s.strip()
        if len(s) < 10 or len(s) > 240:
            continue
        if any(k in s for k in ACTION_KEYWORDS) and ("部" in s or "公司" in s):
            pos = text.find(s)
            ln = text[: pos].count("\n") + 1 if pos >= 0 else offset_line
            out.append((ln, s))
    return out


def extract_candidates(conn, filename: str, content: bytes) -> list[dict]:
    """从纪要文件提取候选项。识别失败抛 ExtractError；无候选返回空列表。"""
    text = read_text(filename, content)
    if not text or not text.strip():
        raise ExtractError("未能从文件中读取到文本内容（可能为扫描件），请手工录入或后续接入 OCR")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    meeting_date = parse_meeting_date(text)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    meeting_name = ""
    if lines and ("纪要" in lines[0] or "会议" in lines[0]) and len(lines[0]) <= 80:
        meeting_name = lines[0]
    source_name = f"{filename} {meeting_name}"
    type_ids = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM task_types WHERE active = 1").fetchall()}
    lookup, dept_by_id = _load_dept_lookup(conn)
    raw_items = _split_items(text)
    candidates: list[dict] = []
    for line_no, raw in raw_items:
        body = _strip_number_prefix(raw)
        if len(body) < 6:
            continue
        hits = _find_depts(body, lookup)
        has_action = any(k in body for k in ACTION_KEYWORDS)
        if not hits and not has_action:
            continue
        owner_id, helper_ids = detect_owner_helpers(body, hits, dept_by_id)
        type_id, type_name = suggest_type(body, source_name, type_ids)
        deadline = parse_deadline(body, meeting_date)
        # 无责任部门且无截止日期的综述句不作为待办候选
        if not owner_id and not deadline:
            continue
        title = derive_title(body)
        confidence = "high" if (owner_id and deadline and meeting_date) else ("medium" if (owner_id or deadline) else "low")
        excerpt = f"第 {line_no} 行：{body[:90]}{'…' if len(body) > 90 else ''}"
        helper_names = [dept_by_id[h]["name"] for h in helper_ids]
        due_on = deadline.isoformat() if deadline else None
        confidence_label = {"high": "高", "medium": "中", "low": "低"}[confidence]
        source = meeting_name or filename
        candidates.append({
            "title": title,
            "description": body,
            "type_id": type_id,
            "type_name": type_name,
            "suggested_type_id": type_id,
            "suggested_type_name": type_name,
            "source": source,
            "occurred_on": meeting_date.isoformat() if meeting_date else None,
            "due_on": due_on,
            "suggested_due_on": due_on,
            "owner_dept_id": owner_id,
            "owner_dept_name": dept_by_id[owner_id]["name"] if owner_id else None,
            "helper_dept_ids": helper_ids,
            "helper_names": helper_names,
            "helper_dept_names": helper_names,
            "excerpt": excerpt,
            "source_excerpt": excerpt,
            "page_hint": line_no,
            "source_line": line_no,
            "confidence": confidence,
            "confidence_label": confidence_label,
        })
    return candidates
