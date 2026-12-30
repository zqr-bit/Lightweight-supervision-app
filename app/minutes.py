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

from . import db, config


class ExtractError(Exception):
    pass


# 部门常用简称 → 标准部门名（用于匹配纪要口语化表述）
COMPUTE_COMPANY = "金开新能智算科技（上海）有限公司"
COMPUTE_UNITS = ("金开智算工程管理部", "金开智算投资发展部", "金开智算客户市场部", "金开智算生产运维部")
CONFIRMED_UNITS = {
    "供应链子公司": "上海金开新能供应链管理有限公司",
    "火电工作组": "贵州毕节超超临界高效火电专项工作组",
    "智算子公司": COMPUTE_COMPANY,
}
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
    r"^\s*(?:\d{1,2}\s*[\.、．\)]|[（(]\s*\d{1,2}\s*[）)]|[-•●·*]\s*)\s*(.+?)\s*$"
)
_HEADING_RE = re.compile(r"^\s*(?:[一二三四五六七八九十]+[、.．]|第[一二三四五六七八九十]+[部分章节])\s*\S{0,20}$")
_CN_SECTION_RE = re.compile(r"^\s*[一二三四五六七八九十]+[、.．]\s*\S+")
_CN_SUBSECTION_RE = re.compile(r"^\s*[（(][一二三四五六七八九十]+[）)]\s*\S+")
_PAGE_MARK_RE = re.compile(r"^\s*[-–—]?\s*\d{1,3}\s*[-–—]?\s*$")
_DATE_CN_RE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_DATE_CN_DUE_RE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*(?:前|之前)")
_DATE_ISO_RE = re.compile(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})")
_MD_RE = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_MONTH_END_RE = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*底")
_ASSIGN_RE = re.compile(r"(牵头|主办|主责|负责(?!\s*(?:协办|配合|协同|协助)))")
_OWNER_HOST_RE = re.compile(r"([\u4e00-\u9fffA-Za-z0-9]{2,20})主办")
_OWNER_DUTY_RE = re.compile(r"([\u4e00-\u9fffA-Za-z0-9]{2,20})(?:负责(?!协办|配合|协同|协助)|主责)")
_OWNER_LEAD_RE = re.compile(r"([\u4e00-\u9fffA-Za-z0-9]{2,20})牵头")
_HELPER_RE = re.compile(r"协办|配合|协同|协助")
_HELPER_FIELD = re.compile(r"^(?:(?:部门|单位|方)(?:为|是)?[：:]?|[：:]|为)")
_NO_HELPER = re.compile(r"(?:无须|无需|不需要|不需|不设|无|不安排|不涉及)(?:其他部门|部门|单位)?$")
_UNIT_JOIN = re.compile(r"、|以及|和|及|与|/|／|并由")
_SKIP_LINE_RE = re.compile(r"^(?:（本页无正文）|\(本页无正文\)|会议出席人员：?|记录：.*)$")
_NAME_LIST_RE = re.compile(r"^[\u4e00-\u9fff]{1,4}(?:、[\u4e00-\u9fff]{1,4}){2,}[\u4e00-\u9fff、]*$")
_STOP_SECTION_RE = re.compile(r"^(?:会议出席人员|出席人员|记录)[:：]?")
_UNIT_SUFFIX_RE = re.compile(r"(部|公司|中心|组|单位|分公司)$")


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
    # 去除各页重复的短页眉，保留行号；不删除带责任人或办理动作的正文。
    lines = [page.splitlines() for page in pages]
    if len(lines) > 1 and all(lines):
        header = lines[0][0].strip()
        if (0 < len(header) <= 40 and all(part[0].strip() == header for part in lines)
                and not _ASSIGN_RE.search(header) and not re.search(r"[，。；：]", header)
                and not any(k in header for k in ACTION_KEYWORDS)):
            for part in lines[1:]:
                part[0] = ""
    return "\n".join("\n".join(part) for part in lines)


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
    m = _DATE_CN_DUE_RE.search(text)
    if m:
        due = _valid(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if due and due != meeting_date:
            return due
    m = _DATE_ISO_RE.search(text)
    if m and ("前" in text[m.end(): m.end() + 3] or "截止" in text):
        due = _valid(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if due and due != meeting_date:
            return due
    base_year = meeting_date.year if meeting_date else date.today().year
    base_month = meeting_date.month if meeting_date else 12
    m = _MD_RE.search(text)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        if not 1 <= month <= 12:
            return None
        year = base_year + 1 if month < base_month else base_year
        due = _valid(year, month, day)
        if due and due != meeting_date:
            return due
        return None
    m = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月底", text)
    if m:
        y, mo = map(int, m.groups())
        return date(y, mo, calendar.monthrange(y, mo)[1]) if _valid(y, mo, 1) else None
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
    from . import trial
    rows = trial.catalog(conn)[0] if config.MDM_PILOTS is not None and not isinstance(conn, db.Rehearsal) else conn.execute(
        "SELECT dept_id, name, sort FROM departments WHERE active = 1 AND dept_id != 1 ORDER BY sort, dept_id"
    ).fetchall()
    lookup: list[tuple[str, int, str]] = []
    by_id: dict[int, dict] = {}
    for r in rows:
        by_id[r["dept_id"]] = dict(r)
        aliases = set(DEPT_ALIASES.get(r["name"], [r["name"]])) | {r["name"]}
        aliases.update(short for short, full in CONFIRMED_UNITS.items() if full == r["name"])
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


def _match_dept_name(name: str, lookup: list[tuple[str, int, str]]) -> int | None:
    name = (name or "").strip()
    if not name:
        return None
    if name in CONFIRMED_UNITS or name == "数智化工作组":
        return _helper_id(name, lookup)
    for alias, dept_id, std in lookup:
        if name == alias or name == std or name.endswith(alias):
            return dept_id
    return None


def _clean_unit_name(name: str) -> str:
    name = (name or "").strip(" ，,。；;：:、")
    name = re.sub(r"^(?:由|请|由请)", "", name)
    return name.strip()


def _helper_names(text, lookup):
    """Parse names on either side of the role. Never infer a whole list from a suffix."""
    if not _HELPER_RE.search(text):
        return []
    aliases = {re.sub(r"\s+", "", a) for a, _, _ in lookup}
    names = []
    for m in _HELPER_RE.finditer(text):
        before = re.split(r"[，,。；;！!？?\n]",text[:m.start()])[-1]
        after = re.split(r"[。；;！!？?\n]",text[m.end():],1)[0]
        field = _HELPER_FIELD.match(after)
        if _NO_HELPER.search(before):
            continue
        if field:
            parts = re.split(r"[，,]",after[field.end():])
            group = parts[0]
            for part in parts[1:]:
                if part not in aliases and not _UNIT_SUFFIX_RE.search(part):
                    break
                group += "、" + part
            if group in ("无","无需","无须","不涉及","不需要","无协办"):
                continue
        else:
            group = re.split(r"(?:主办|牵头|主责|负责|协办|协同|配合|协助)[、及和与]",before)[-1]
            group = re.sub(r"(?:负责|共同|联合|予以|全力|积极)+$", "", group)
            if m[0] != "协办" and group not in aliases and not _UNIT_SUFFIX_RE.search(group):
                # “配合完成工作”本身没有指定协办部门。
                continue
        group = _clean_unit_name(group)
        # A full organization name may contain a conjunction itself.
        parts = [group] if group in aliases else _UNIT_JOIN.split(group)
        for raw in parts:
            name = _clean_unit_name(raw)
            if not name or len(name)>100:
                name = "协办部门待核对"
            if name not in names:
                names.append(name)
    return names


def parse_responsible_units(text: str, lookup=()) -> tuple[str | None, list[str]]:
    """Normalize spacing only for recognition. Keep source text and offsets unchanged."""
    text = re.sub(r"[^\S\n]+", "", text)
    owner_name: str | None = None
    text = text.replace(COMPUTE_COMPANY, "智算子公司").replace(COMPUTE_COMPANY.replace("（上海）", "(上海)"), "智算子公司")
    host = _OWNER_HOST_RE.search(text)
    if host:
        owner_name = _clean_unit_name(host.group(1))
    if not owner_name:
        duty = _OWNER_DUTY_RE.search(text)
        if duty:
            owner_name = _clean_unit_name(duty.group(1))
    if not owner_name:
        lead = _OWNER_LEAD_RE.search(text)
        if lead:
            lead_name = _clean_unit_name(lead.group(1))
            if _UNIT_SUFFIX_RE.search(lead_name):
                owner_name = lead_name
    return owner_name, _helper_names(text, lookup)


def _helper_id(name,lookup):
    # Ambiguous aliases must be reviewed instead of silently taking the first department.
    ids = {did for alias,did,_ in lookup if re.sub(r"\s+", "", alias) == name}
    if name in CONFIRMED_UNITS and any(did in ids and std != CONFIRMED_UNITS[name] for _, did, std in lookup):
        return None
    return next(iter(ids)) if len(ids)==1 else None


def detect_owner_helpers(text, hits, dept_by_id, lookup, owner_name, helper_names):
    owner_id = _match_dept_name(owner_name, lookup) if owner_name else None
    helpers = [hid for name in helper_names if (hid := _helper_id(name,lookup)) is not None]

    if not owner_name and helpers:
        # 仅写“财务资产部协办”时，不把第一个协办部门当成主办。
        owner_id = next((h["dept_id"] for h in hits if h["dept_id"] not in helpers), None)
    if owner_name or helper_names:
        # 已识别出主办单位时，即使该单位不在组织库，也不把协办部门误作主办。
        uniq_helpers = []
        for hid in helpers:
            if hid != owner_id and hid not in uniq_helpers and hid in dept_by_id:
                uniq_helpers.append(hid)
        uniq_helpers.sort(key=lambda d: (dept_by_id[d]["sort"], d))
        return owner_id, uniq_helpers

    if not hits:
        return None, []
    clauses = [(m.group(0), m.start(), m.end()) for m in re.finditer(r"[^，,。；;！!]+", text)]
    for clause, cs, ce in clauses:
        clause_hits = [h for h in hits if cs <= h["start"] < ce]
        if not clause_hits:
            continue
        is_owner_kw = any(k in clause for k in ("牵头", "负责", "主办", "主责"))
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
    if "年度专项" in text and "挂牌" not in text + source_name:
        name = "年度专项"
    elif "挂牌" in source_name or "督办" in source_name:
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
        compact = re.sub(r"\s+", "", p)
        role = _HELPER_RE.match(compact)
        if role and _HELPER_FIELD.match(compact[role.end():]):
            continue
        if re.fullmatch(r".*(牵头|负责|主办|主责|配合|协办|协同|协助)", compact):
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
    # 背景、趋势和问题描述后面的办理动作更适合作为标题。
    if len(cleaned) > 1 and cleaned[0].startswith(("结合", "对照", "根据", "依据")):
        cleaned = cleaned[1:]
    if cleaned[0].endswith(("方面", "趋势", "问题", "背景")):
        for i, clause in enumerate(cleaned[1:], 1):
            if clause.startswith(ACTION_KEYWORDS + ("完善", "督促", "强化", "建立", "派驻")):
                cleaned = cleaned[i:]
                break
    title = cleaned[0]
    if len(title) < 8 and len(cleaned) > 1 and len(title) + len(cleaned[1]) <= 30:
        title = title + "，" + cleaned[1]
    title = title[:30].rstrip("，,。；;")
    return title or text[:28]


def _strip_number_prefix(text: str) -> str:
    text = text.strip()
    text = re.sub(r"^(?:\d{1,2}\s*[\.、．\)]|[（(]\s*\d{1,2}\s*[）)]|[一二三四五六七八九十]+\s*[、.．]|[-•●·*])\s*", "", text)
    return text.strip()


def _is_page_mark(line: str) -> bool:
    return bool(_PAGE_MARK_RE.match(line))


def _is_heading(line: str) -> bool:
    if _HEADING_RE.match(line) or _CN_SECTION_RE.match(line) or _CN_SUBSECTION_RE.match(line):
        return not _ASSIGN_RE.search(line)
    return False


def _is_numbered_item(line: str) -> re.Match[str] | None:
    if _is_page_mark(line) or _is_heading(line):
        return None
    m = _NUM_ITEM_RE.match(line)
    if not m:
        return None
    body = m.group(1).strip()
    if _is_page_mark(body) or re.fullmatch(r"\d{1,3}", body):
        return None
    return m


def _normalize_lines(text: str) -> list[tuple[int, str]]:
    """去掉页码、拼接 PDF 折行，保留原始起始行号。"""
    raw_lines = text.splitlines()
    prepared: list[tuple[int, str]] = []
    for idx, raw in enumerate(raw_lines, start=1):
        line = raw.strip()
        if _STOP_SECTION_RE.match(line):
            break
        if not line or _is_page_mark(line) or _SKIP_LINE_RE.match(line) or _NAME_LIST_RE.match(line):
            continue
        prepared.append((idx, line))

    merged: list[tuple[int, str]] = []
    for idx, line in prepared:
        if not merged:
            merged.append((idx, line))
            continue
        prev_idx, prev = merged[-1]
        prev_incomplete = (not prev.endswith(("。", "；", ";", "！", "？", "："))) and (
            (not _is_heading(prev)) or prev.endswith(("、", "，", ","))
        )
        starts_new = bool(
            _is_heading(line)
            or re.match(r"^(?:会议)?(?:时间|日期|地点|主持人|参会部门)[：:]", prev)
            or _is_numbered_item(line)
            or line.endswith("：")
            or not prev_incomplete
        )
        if starts_new:
            merged.append((idx, line))
        else:
            merged[-1] = (prev_idx, prev + line)
    return merged


def _split_compound(sentence: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"[；;]", sentence) if p.strip()]
    if len(parts) <= 1:
        return [sentence]
    if not any(_ASSIGN_RE.search(p) for p in parts[1:]):
        return [sentence]
    out: list[str] = []
    buf = parts[0]
    for part in parts[1:]:
        if _ASSIGN_RE.search(part):
            if buf:
                out.append(buf)
            buf = part
        else:
            buf = f"{buf}；{part}"
    if buf:
        out.append(buf)
    return out or [sentence]


def _split_items(text: str) -> list[tuple[int, str]]:
    """返回 [(起始行号(1-based), 待办句文本)]。"""
    lines = _normalize_lines(text)
    items: list[tuple[int, list[str]]] = []
    current: list[str] | None = None
    cur_line = 0
    for idx, line in lines:
        numbered = _is_numbered_item(line)
        if numbered:
            body = numbered.group(1).strip()
            current = [body]
            cur_line = idx
            items.append((cur_line, current))
            continue
        if _is_heading(line) or line.endswith("："):
            current = None
            continue
        if _ASSIGN_RE.search(line):
            current = [line]
            cur_line = idx
            items.append((cur_line, current))
            continue
        if current is not None:
            current.append(line)
        else:
            current = None
    out: list[tuple[int, str]] = []
    for ln, chunk in items:
        sentence = "".join(chunk).strip()
        if len(sentence) < 8:
            continue
        for part in _split_compound(sentence):
            if len(part) >= 8:
                out.append((ln, part))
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
    return extract_text_candidates(conn, filename, read_text(filename, content))


def _analyze_units(text, lookup, dept_by_id):
    hits = _find_depts(text, lookup)
    owner_name, names = parse_responsible_units(text,lookup)
    owner, matched = detect_owner_helpers(text,hits,dept_by_id,lookup,owner_name,names)
    unmatched = [name for name in names if _helper_id(name,lookup) in (None,owner)]
    compact = re.sub(r"\s+","",text)
    explicit = bool(matched or re.search(r"(?:无需|无须|不需要|不需|无|不设)协办|协办(?:部门|单位)?[：:]无", compact))
    return owner_name, owner, hits, dict(matched_helpers=matched, unmatched_helpers=unmatched,
                                         helper_explicit=explicit)


def helper_analysis(conn, text):
    return _analyze_units(text, *_load_dept_lookup(conn))[3]


def unmatched_helpers(conn, text):
    return helper_analysis(conn, text)["unmatched_helpers"]


def extract_text_candidates(conn, filename: str, text: str) -> list[dict]:
    """共用同一份文本生成原文预览与候选事项。"""
    if not text or not text.strip():
        raise ExtractError("未能从文件中读取到文本内容（可能为扫描件），请手工录入或后续接入 OCR")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    meeting_date = parse_meeting_date(text)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    meeting_name = ""
    if lines and ("纪要" in lines[0] or "会议" in lines[0]) and len(lines[0]) <= 80:
        meeting_name = lines[0]
    source_name = f"{filename} {meeting_name}"
    from .workflow import is_annual
    types = [dict(r) for r in conn.execute("SELECT * FROM task_types WHERE active=1 ORDER BY id").fetchall()]
    type_ids = {r["name"]:r["id"] for r in types}
    type_names = {r["id"]:r["name"] for r in types}
    for row in types:
        if is_annual(row):
            type_ids["年度专项"] = row["id"]
            break
    lookup, dept_by_id = _load_dept_lookup(conn)
    raw_items = _split_items(text)
    candidates: list[dict] = []
    for line_no, raw in raw_items:
        body = _strip_number_prefix(raw)
        if len(body) < 6:
            continue
        owner_name, owner_id, hits, analysis = _analyze_units(body, lookup, dept_by_id)
        has_action = any(k in body for k in ACTION_KEYWORDS)
        has_assignment = bool(owner_name or _ASSIGN_RE.search(body))
        if not hits and not has_action and not has_assignment:
            continue
        from . import workflow
        if owner_name == workflow.DIGITAL_GROUP and workflow.group_office(dept_by_id.values()) and (
                config.MDM_LIVE or config.MDM_PILOTS is None):
            owner_id = workflow.DIGITAL_GROUP_ID
            dept_by_id[owner_id] = {"name":workflow.DIGITAL_GROUP}
        helper_ids = analysis["matched_helpers"]
        type_id, type_name = suggest_type(body, source_name, type_ids)
        type_name = type_names.get(type_id,type_name)
        deadline = parse_deadline(body, meeting_date)
        # 无责任部门且无截止日期的综述句不作为待办候选；正式纪要中的主办事项仍保留
        if not owner_id and not deadline and not has_assignment:
            continue
        title = derive_title(body)
        confidence = "high" if (owner_id and deadline and meeting_date) else ("medium" if (owner_id or deadline) else "low")
        excerpt = f"第 {line_no} 行：{body[:90]}{'…' if len(body) > 90 else ''}"
        helper_names = [dept_by_id[h]["name"] for h in helper_ids]
        due_on = deadline.isoformat() if deadline else None
        review = []
        options = []
        if not owner_id and owner_name == "智算子公司":
            options = [did for did, dept in dept_by_id.items() if dept["name"] in COMPUTE_UNITS]
            review.append(f"主办待匹配（{COMPUTE_COMPANY}）请按事项选择承办部门")
        elif not owner_id and owner_name == "数智化工作组":
            review.append("主办待匹配（数智化工作组）日常事务由党委办公室（综合办公室）负责，请核实本项承办部门")
        elif not owner_id:
            review.append("主办待匹配" + ("（" + owner_name + "）" if owner_name else ""))
        unmatched = analysis["unmatched_helpers"]
        for name in unmatched:
            review.append("协办待匹配（" + name + "）")
        if not deadline:
            review.append("截止日期待确认")
        if not meeting_date:
            review.append("会议日期待确认")
        if review and confidence == "high":
            confidence = "medium"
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
            "source_owner": owner_name,
            "owner_unit": CONFIRMED_UNITS.get(owner_name, owner_name),
            "owner_options": options,
            "review_hints": review, **analysis,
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
