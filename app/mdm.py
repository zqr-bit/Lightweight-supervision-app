"""Read the two MDM tables, retaining only fields used by supervision."""
from collections import defaultdict
import os

import httpx

from .management import Units, management_root, pair_units, updated

ORG = "organizationCode organizationName parentOrganizationCode isCompany existenceStatus personInChargeCode responsibleLeaderCode source updateAt"
EMP = "employeeCode fullName enterpriseWechatAccount organizationCode employeeStatus"


def fetch(client, table, fields, page_size=100):
    total = None
    rows = []
    for page in range(1, 1001):
        r = client.get("/data/list", params={"tableName": table, "pageNum": page, "pageSize": page_size})
        r.raise_for_status()
        envelope = r.json()
        if envelope.get("code") != 0:
            raise ValueError("中台接口返回错误")
        data = envelope["data"]
        if total is None:
            total = data["total"]
        batch = data["dataList"]
        if (not isinstance(total, int) or total < 1 or total != data["total"]
                or data["pageNum"] != page or not isinstance(batch, list)
                or len(batch) != min(page_size, total - len(rows))):
            raise ValueError("中台分页不完整或总数变化")
        rows.extend({key: item.get(key) for key in fields.split()} for item in batch)
        if len(rows) == total:
            return rows
    raise ValueError("中台分页超限")


def text(value):
    return str(value if value is not None else "").strip()


def index(rows, field):
    groups = defaultdict(list)
    for row in rows:
        key = text(row[field])
        if key:
            groups[key].append(row)
    return groups


def build(orgs, people):
    """Resolve primary appointments by employee code. Never infer by name."""
    units = {}
    for code, versions in index(orgs, "organizationCode").items():
        signatures = {tuple(text(v[k]) for k in ORG.split() if k != "updateAt") for v in versions}
        if len(signatures) != 1:
            raise ValueError("同一组织编码对应不同业务字段，请中台核对")
        units[code] = max(versions, key=lambda r: updated(r.get("updateAt")) or 0)
    staff = index(people, "employeeCode")
    if not units or any(not text(r["organizationCode"]) for r in orgs) or len(staff) != len(people):
        raise ValueError("缺少组织编码、员工工号或工号重复")
    # The source uses a self-reference for the group root only.
    if "100000" in units and text(units["100000"]["parentOrganizationCode"]) == "100000":
        units["100000"] = dict(units["100000"], parentOrganizationCode=None)
    for code in units:
        seen = set()
        while code:
            if code in seen or code not in units:
                raise ValueError("组织层级循环或缺少上级")
            seen.add(code)
            code = text(units[code]["parentOrganizationCode"])
    active = {}
    accounts = {}
    for code, (p,) in staff.items():
        if p["employeeStatus"] == "离职":
            continue
        if p["employeeStatus"] != "在职":
            raise ValueError("未知员工状态")
        uid = text(p["enterpriseWechatAccount"])
        dept = text(p["organizationCode"])
        if not uid or uid.casefold() in accounts or not text(p["fullName"]):
            raise ValueError("在职人员账号缺失、重名账号或缺少姓名")
        if dept not in units or text(units[dept]["existenceStatus"]) != "1":
            raise ValueError("在职人员的组织缺失或状态异常")
        accounts[uid.casefold()] = code
        active[code] = (uid, text(p["fullName"]), dept)
    if not active:
        raise ValueError("在职人员为空")

    def appointment(row, field):
        code = text(row[field])
        if not code:
            return None, "missing"
        if code not in staff:
            return None, "unknown"
        if code not in active:
            return None, "departed"
        return code, "matched"

    departments = Units()
    for code, d in units.items():
        if text(d["existenceStatus"]) == "1":
            departments[code] = (
                text(d["organizationName"]), text(d["parentOrganizationCode"]), text(d["isCompany"]),
                *appointment(d, "personInChargeCode"), *appointment(d, "responsibleLeaderCode"))
    pair_units(departments, units)
    return departments, active


def profile(directory, userid):
    units, staff = directory
    # Only the exact verified WeCom identity may be bound to a pilot account.
    hits = [(code, name, dept) for code, (uid, name, dept) in staff.items() if uid == userid]
    if len(hits) != 1:
        raise ValueError("试用账号在在职名册中无唯一精确匹配")
    code, name, dept = hits[0]
    dept = management_root(units, dept)
    label, parent, company, lead, status, executive, executive_status = units[dept]
    for pair in getattr(units, "pairs", {}).values():
        if dept in (pair.stock, pair.tech):
            dept, label = pair.tech, pair.label
            lead, status, executive, executive_status = pair[5:]
            break
    return dict(employee=code, name=name, dept=dept, department=label,
                head=staff[lead][1] if lead else None, head_status=status,
                executive=staff[executive][1] if executive else None, executive_status=executive_status)


def download():
    url = httpx.URL(os.environ["MDM_BASE_URL"])
    if url.scheme != "https" or not url.host or url.userinfo or url.path != "/" or url.query or url.fragment:
        raise ValueError("请使用经验证的中台 HTTPS 地址")
    user, password = os.environ["MDM_USER"], os.environ["MDM_PASSWORD"]
    if not user or not password:
        raise ValueError("缺少中台凭据")
    with httpx.Client(base_url=url, auth=(user, password), timeout=60, trust_env=False,
                      follow_redirects=False) as client:
        orgs = fetch(client, "MDOrganization", ORG)
        people = fetch(client, "MDPersonnel", EMP)
    return build(orgs, people)


def publish(conn, directory, pilots):
    """Publish the weekly roster and refresh existing live memberships atomically."""
    from . import db, config
    units, staff = directory
    if not config.MDM_LIVE and (len(set(pilots)) != 2 or len(pilots) != 2):
        raise ValueError("试用仅允许两个明确指定的账号")
    with db.tx(conn):
        live = {r["userid"]: r["name"] for r in conn.execute(
            "SELECT userid,name FROM users WHERE active=1").fetchall()}
        if not config.MDM_LIVE and set(live) != set(pilots):
            raise ValueError("试用名单必须和现有两个账号完全一致")
        for uid in (() if config.MDM_LIVE else pilots):
            if profile(directory, uid)["name"] != live[uid]:
                raise ValueError("试用成员姓名与中台不一致")
        conn.execute("DELETE FROM md_pairs")
        conn.execute("DELETE FROM md_staff")
        conn.execute("DELETE FROM md_units")
        for code, fields in units.items():
            conn.execute("""INSERT INTO md_units
                (code,name,parent_code,is_company,head_code,head_status,executive_code,executive_status)
                VALUES (?,?,?,?,?,?,?,?)""", (code, *fields))
        pairs = getattr(units, "pairs", {})
        for p in pairs.values():
            conn.execute("""INSERT INTO md_pairs
                (stock,tech,label,stock_at,tech_at,head_code,head_status,executive_code,executive_status)
                VALUES (?,?,?,?,?,?,?,?,?)""", tuple(p))
        for code, fields in staff.items():
            conn.execute("""INSERT INTO md_staff (employee_code,wecom_id,name,unit_code)
                            VALUES (?,?,?,?)""", (code, *fields))
        if config.MDM_LIVE:
            from .live import project
            project(conn, set(live))
            conn.execute("DELETE FROM app_settings WHERE key='mdm_visible_at'")
    return {"units": len(units), "staff": len(staff), "merged": len(pairs),
            "pending_review": sum("review" in (p.head_status,p.executive_status) for p in pairs.values()),
            "unresolved_heads": sum(v[2]=="n" and not v[3] for v in units.values()),
            "missing_active_parent": sum(bool(v[1]) and v[1] not in units for v in units.values())}


def main():
    from . import config, db
    import argparse
    parser = argparse.ArgumentParser(description="核对中台组织和在职员工，默认只读")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    pilots = config.MDM_PILOTS
    if not config.MDM_LIVE and (not pilots or len(pilots) != 2):
        raise SystemExit("请先配置两名试用成员")
    try:
        directory = download()
        for uid in (() if config.MDM_LIVE else pilots):
            profile(directory, uid)
        if not args.apply:
            print("试用账号已匹配，未写入", len(directory[0]), len(directory[1]))
            return
        conn = db.get_conn()
        try:
            print(publish(conn, directory, pilots))
        finally:
            conn.close()
    except Exception as exc:
        raise SystemExit("中台同步未完成，保留原名册 " + type(exc).__name__) from None


if __name__ == "__main__":
    main()
