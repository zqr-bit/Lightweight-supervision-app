"""Opt-in integration tests always create their own disposable cluster."""
from contextlib import contextmanager
from pathlib import Path
import secrets
import socket
import subprocess
import sys

import pgserver
import psycopg
from psycopg import sql


@contextmanager
def cluster(root):
    binaries = Path(pgserver.__file__).parent / "pginstall" / "bin"
    data = root / "pgdata"

    def run(name, *args):
        exe = binaries / (name + (".exe" if sys.platform == "win32" else ""))
        subprocess.run([exe, "-D", data, *args], check=True, cwd=root)

    password = secrets.token_hex(24)
    pw = root / "initpw"
    pw.write_text(password, encoding="ascii")
    try:
        run("initdb", "-U", "postgres", "-A", "scram-sha-256", "--pwfile", pw,
            "--encoding=UTF8", "--locale=C")
    finally:
        pw.unlink()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    run("pg_ctl", "-l", root / "pg.log", "-o", f"-h 127.0.0.1 -p {port} -F", "-w", "start")
    try:
        admin = dict(host="127.0.0.1", port=port, user="postgres", password=password, autocommit=True)
        opts = dict(host="127.0.0.1", port=port, user="duban_test",
                    dbname="duban_test", password=secrets.token_hex(24))
        with psycopg.connect(**admin, dbname="postgres") as conn:
            conn.execute(sql.SQL("CREATE ROLE duban_test LOGIN PASSWORD {}").format(sql.Literal(opts["password"])))
            conn.execute("CREATE DATABASE duban_test")
        with psycopg.connect(**admin, dbname="duban_test") as conn:
            conn.execute("CREATE SCHEMA duban AUTHORIZATION duban_test")
        # Windows creates a process per connection. Reuse only local test sessions.
        from psycopg_pool import ConnectionPool
        from unittest.mock import patch
        from psycopg.rows import dict_row
        with ConnectionPool(kwargs=dict(**opts, autocommit=True, row_factory=dict_row,
                            options="-c search_path=duban -c lock_timeout=20000"),
                            min_size=1, max_size=8, close_returns=True) as pool:
            def checkout(**kwargs):
                assert all(kwargs[k] == v for k, v in opts.items())
                return pool.getconn()
            with patch("app.postgres.connect", checkout):
                yield opts
    finally:
        run("pg_ctl", "-m", "fast", "-w", "stop")
