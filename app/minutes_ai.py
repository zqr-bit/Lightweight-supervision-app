"""Optional isolated text-only second pass. Never grant or dispatch on model output."""
import json
import socket
import re

SOCKET = "/run/duban-minutes.sock"


def enrich(items):
    parts = [x["description"] for x in items]
    if not 1 <= len(parts) <= 16 or sum(map(len, parts)) > 4200:
        return "skip"
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(1.5)
            sock.connect(SOCKET)
            sock.sendall(json.dumps(parts, ensure_ascii=False).encode() + b"\n")
            result = json.loads(sock.makefile("rb").readline(65536))
        status = result.get("status")
        if status != "done":
            return "pending" if status == "pending" else "fallback"
        rows = result["rows"]
        if not isinstance(rows, list) or len(rows) != len(items) or not all(
            isinstance(r, list) and len(r) == 4 and all(isinstance(x, str) for x in r) for r in rows
        ):
            return "fallback"
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return "fallback"
    for item, (owner, helpers, due, title) in zip(items, rows):
        text = item["description"]
        hints = []
        if owner and owner in text and owner not in (item.get("source_owner"), item.get("owner_dept_name")):
            hints.append("主办建议 " + owner[:32])
        if due and due != item.get("due_on") and re.fullmatch(r"20\d\d-\d\d-\d\d", due):
            hints.append("请核对日期 " + due)
        for name in re.split("[、,，]", helpers):
            if name and name in text and name not in item.get("helper_names", []):
                hints.append("请核对协办 " + name[:32])
        if (re.fullmatch(r"[\w\u4e00-\u9fff、，（）《》-]{6,45}", title)
                and all(x in text for x in re.findall(r"\d+", title))
                and sum(title[i:i+2] in text for i in range(len(title)-1)) >= len(title)*0.45):
            item["title"] = title
        if hints:
            item["review_hints"].append("模型提示 " + "，".join(hints[:4]))
    return "done"
