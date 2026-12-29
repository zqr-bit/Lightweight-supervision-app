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


# Use the two root organizations, not a broad name match against unrelated subsidiaries.
# The Shanghai supply chain unit is kept even if its corporate flag changes.
def management_root(units, code):
    current = code
    while current in units and current not in ("200074", "200077"):
        name, parent, kind = units[current][:3]
        if current != "600300" and (kind.lower() != "n" or name.endswith("公司") and not name.endswith("分公司")
                                   or "项目公司" in name):
            break
        if parent in ("100000", "200000"):
            return current
        current = parent
    return code


DIRECTORY = """
WITH RECURSIVE eligible AS (
    SELECT code,parent_code FROM md_units WHERE code NOT IN ('100000','200000','200074','200077') AND
        (code='600300' OR (lower(is_company)='n' AND replace(name,'项目公司','')=name
         AND (substr(name,length(name)-1)<>'公司' OR substr(name,length(name)-2)='分公司')))
), org_routes(code,target,is_shared) AS (
    SELECT d.code,COALESCE(p.tech,d.code),0
    FROM eligible d LEFT JOIN md_pairs p ON p.stock=d.code
    WHERE d.parent_code IN ('100000','200000')
    UNION ALL
    SELECT d.code,r.target,CASE WHEN d.code IN ('100067','200067') THEN 1 ELSE r.is_shared END
      FROM eligible d JOIN org_routes r ON r.code=d.parent_code
), org_staff AS (
    SELECT s.employee_code, s.wecom_id, s.name, r.target AS unit_code, r.is_shared
    FROM md_staff s JOIN org_routes r ON r.code=s.unit_code
), org_units AS (
    SELECT d.code,COALESCE(p.label,d.name) AS name,d.parent_code,
           'n' AS is_company,
           CASE WHEN p.tech IS NULL THEN d.head_code ELSE p.head_code END AS head_code,
           COALESCE(p.head_status,d.head_status) AS head_status,
           CASE WHEN p.tech IS NULL THEN d.executive_code ELSE p.executive_code END AS executive_code,
           COALESCE(p.executive_status,d.executive_status) AS executive_status
    FROM md_units d LEFT JOIN md_pairs p ON p.tech=d.code
    JOIN org_routes r ON r.code=d.code AND r.target=d.code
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
