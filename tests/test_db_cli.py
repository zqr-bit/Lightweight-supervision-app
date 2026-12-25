"""数据库命令行：生产首次部署用 grant-admin 引导首位管理员。"""

from __future__ import annotations

from app import db


def _roles(conn, userid: str) -> list[tuple[str, int]]:
    rows = conn.execute(
        "SELECT role, scope_dept_id FROM roles WHERE userid = ? ORDER BY role", (userid,)
    ).fetchall()
    return [(r["role"], r["scope_dept_id"]) for r in rows]


def test_grant_admin_grants_role_idempotently(conn, capsys):
    assert _roles(conn, "liuyang") == []

    assert db._main(["grant-admin", "liuyang"]) == 0
    assert ("admin", 0) in _roles(conn, "liuyang")
    first = capsys.readouterr().out
    assert "已授予管理员角色" in first and "刘洋" in first

    # 重复执行不报错、不产生重复角色
    assert db._main(["grant-admin", "liuyang"]) == 0
    assert _roles(conn, "liuyang").count(("admin", 0)) == 1


def test_grant_admin_rejects_unknown_and_inactive(conn, capsys):
    assert db._main(["grant-admin", "nobody"]) == 1
    assert "成员不存在" in capsys.readouterr().err
    assert _roles(conn, "nobody") == []

    conn.execute("UPDATE users SET active = 0 WHERE userid = 'heping'")
    assert db._main(["grant-admin", "heping"]) == 1
    assert "已停用" in capsys.readouterr().err
    assert _roles(conn, "heping") == []
