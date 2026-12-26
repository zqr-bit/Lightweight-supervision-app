"""Database isolation, production bootstrap and concurrent numbering."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from app import config, db, workflow
from conftest import dt


def test_reset_refuses_production(monkeypatch):
    marker = config.UPLOAD_DIR / "marker"
    marker.write_bytes(b"keep")
    monkeypatch.setattr(config, "DEV_MODE", False)
    with pytest.raises(RuntimeError):
        db.reset_db()
    assert marker.read_bytes() == b"keep"


def test_concurrent_dispatch(conn):
    barrier = Barrier(4)

    def create(i):
        with closing(db.get_conn()) as c:
            barrier.wait(timeout=20)
            return workflow.create_task(c, "zhangwei", {
                "title": f"并发派发{i}", "description": "核对", "type_id": 1,
                "source": "会议纪要", "occurred_on": "2026-12-20", "due_on": "2026-12-31",
                "owner_dept_id": 11, "helper_dept_ids": [12],
            }, now=dt(2026, 12, 21, 10))["code"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert len(set(pool.map(create, range(4)))) == 4
    assert db.counts(conn)["tasks"] == 4


def test_prod_bootstrap_and_target_guard(monkeypatch):
    if config.DB_BACKEND == "sqlite":
        monkeypatch.setattr(config, "APP_ENV", "prod")
        with pytest.raises(RuntimeError):
            db.get_conn()
        return
    from app.main import bootstrap_database
    db.reset_db(seed_base=False)
    monkeypatch.setattr(config, "DEV_MODE", False)
    bootstrap_database()
    bootstrap_database()
    with closing(db.get_conn()) as conn:
        counts = db.counts(conn)
        assert counts["task_types"] == 4
        assert counts["tasks"] == counts["users"] == counts["roles"] == 0
    monkeypatch.setitem(config.PG_TEST, "dbname", "wrong_database")
    with pytest.raises(RuntimeError, match="Invalid temporary database"):
        db.init_db()
