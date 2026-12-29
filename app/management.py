"""Combine only peer units under the two configured roots. Preserve raw MDM rows."""
from collections import defaultdict
from typing import NamedTuple


class Pair(NamedTuple):
    stock: str
    tech: str
    label: str
    stock_at: int | None
    tech_at: int | None
    head: str | None
    head_status: str
    executive: str | None
    executive_status: str


class Units(dict):
    def __init__(self):
        super().__init__()
        self.pairs = {}


ALIASES = {
    "党委办公室（综合办公室）": "综合办公室",
    "党委组织部（人力资源部）": "人力资源部",
    "华南分公司筹备组": "华南分公司",
    "纪检监察部": "监察部",
}


def updated(value):
    raw = str(value).strip()
    if raw.isascii() and raw.isdecimal() and len(raw) <= 18 and int(raw) > 0:
        return int(raw)
    return None


def pair_units(units, raw):
    groups = defaultdict(lambda: defaultdict(list))
    for code, (name, parent, kind, *_) in units.items():
        if name and parent in ("100000", "200000") and kind.lower() == "n" and code not in ("100000","200000"):
            groups[ALIASES.get(name, name)][parent].append(code)
    for label, sides in groups.items():
        if len(sides["100000"]) != 1 or len(sides["200000"]) != 1:
            continue
        a, b = sides["100000"][0], sides["200000"][0]
        x, y = updated(raw[a].get("updateAt")), updated(raw[b].get("updateAt"))

        def choose(field, offset):
            left, right = units[a][offset:offset+2], units[b][offset:offset+2]
            if str(raw[a].get(field) or "").strip() == str(raw[b].get(field) or "").strip():
                return left
            if not x or not y or x == y:
                return None, "review"
            # Never resurrect a previous appointee if a newer row removed the role.
            return left if x > y else right

        units.pairs[b] = Pair(a,b,label,x,y,*choose("personInChargeCode",3),
                              *choose("responsibleLeaderCode",5))


# Common projection for dispatch, user identity and board permissions. No separate writes to users.
DIRECTORY = """
WITH org_staff AS (
    SELECT s.employee_code, s.wecom_id, s.name, COALESCE(p.tech,s.unit_code) AS unit_code
    FROM md_staff s LEFT JOIN md_pairs p ON p.stock=s.unit_code
), org_units AS (
    SELECT d.code,COALESCE(p.label,d.name) AS name,COALESCE(parent_pair.tech,d.parent_code) AS parent_code,
           d.is_company,
           CASE WHEN p.tech IS NULL THEN d.head_code ELSE p.head_code END AS head_code,
           COALESCE(p.head_status,d.head_status) AS head_status,
           CASE WHEN p.tech IS NULL THEN d.executive_code ELSE p.executive_code END AS executive_code,
           COALESCE(p.executive_status,d.executive_status) AS executive_status
    FROM md_units d LEFT JOIN md_pairs p ON p.tech=d.code
    LEFT JOIN md_pairs parent_pair ON parent_pair.stock=d.parent_code
    WHERE NOT EXISTS (SELECT 1 FROM md_pairs hidden WHERE hidden.stock=d.code)
)
"""


def summary(conn):
    rows = conn.execute("""SELECT p.*,h.name AS head,e.name AS executive
        FROM md_pairs p LEFT JOIN md_staff h ON p.head_code=h.employee_code
        LEFT JOIN md_staff e ON p.executive_code=e.employee_code
        ORDER BY CASE WHEN p.head_status='review' OR p.executive_status='review' THEN 0 ELSE 1 END,p.label""").fetchall()
    from datetime import datetime, timezone, timedelta

    def stamp(value):
        if not value:
            return "时间缺失"
        try:
            return datetime.fromtimestamp(value / 1000, timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, OSError, OverflowError):
            return "时间无效"

    return [dict(row, stock_time=stamp(row["stock_at"]), tech_time=stamp(row["tech_at"])) for row in rows]
