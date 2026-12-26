"""PostgreSQL connection for the dedicated supervision cluster."""
import re
from psycopg import connect
from psycopg.rows import dict_row

from . import config


class Connection:
    def __init__(self):
        opts = config.PG_TEST
        if opts is None:
            if config.APP_ENV != "prod":
                raise RuntimeError("Production database requires prod mode")
            opts = dict(host="/run/duban-pg", port=55432,
                        dbname="duban_db", user="duban_user")
        elif config.APP_ENV != "dev" or (opts["host"], opts["dbname"], opts["user"]) != (
                "127.0.0.1", "duban_test", "duban_test"):
            raise RuntimeError("Invalid temporary database")
        self.raw = connect(**opts, autocommit=True, row_factory=dict_row,
            connect_timeout=5, options="-c search_path=duban -c lock_timeout=20000")
        try:
            identity = self.raw.execute("""
                SELECT current_database() AS db, current_user AS usr, current_schema() AS ns,
                       rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication AS privileged
                FROM pg_roles WHERE rolname = current_user""").fetchone()
            if identity != dict(db=opts["dbname"], usr=opts["user"], ns="duban", privileged=False):
                raise RuntimeError("Unexpected database, role or schema")
        except BaseException:
            self.close()
            raise

    def close(self):
        self.raw.close()

    def execute(self, sql, params=None):
        # Translate the fixed SQL templates used by the application, never parameter values.
        if "INSERT OR IGNORE INTO" in sql:
            sql = sql.replace("INSERT OR IGNORE INTO", "INSERT INTO").rstrip() + " ON CONFLICT DO NOTHING"
        sql = sql.replace("GROUP_CONCAT(m2.dept_id)", "string_agg(m2.dept_id::text, ',' ORDER BY m2.dept_id)")
        sql = sql.replace(" LIKE ", " ILIKE ")
        if params:
            sql = sql.replace("%", "%%")
            if isinstance(params, dict):
                sql = re.sub(r"(?<!:):([a-zA-Z_]\w*)", r"%(\1)s", sql)
            else:
                sql = sql.replace("?", "%s")
        return self.raw.execute(sql, params or None)
