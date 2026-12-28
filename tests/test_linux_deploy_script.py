"""Linux 部署脚本的 env 合并逻辑：升级不得抹掉已填的企业微信与域名配置。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "linux-migrate.sh"


def _env_merge_code() -> str:
    text = SCRIPT.read_text(encoding="utf-8").replace("\r\n", "\n")
    anchor = '"$INSTALL_DIR/.venv/bin/python" - "$env_file" "$INSTALL_DIR" "$BIND_HOST" "$BIND_PORT" "$HOST_SET" "$PORT_SET"'
    start = text.index(anchor)
    start = text.index("<<'PY'\n", start) + len("<<'PY'\n")
    end = text.index("\nPY\n}", start)
    return text[start:end]


def _run_merge(env_file: Path, install_dir: Path, host: str = "127.0.0.1",
               port: str = "8000", host_set: str = "0", port_set: str = "0") -> None:
    r = subprocess.run(
        [sys.executable, "-c", _env_merge_code(), str(env_file), str(install_dir),
         host, port, host_set, port_set],
        capture_output=True, text=True, encoding="utf-8",
    )
    assert r.returncode == 0, r.stderr


def _parse(env_file: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            out[key] = value
    return out


def test_fresh_install_writes_prod_env(tmp_path):
    env_file = tmp_path / "env"
    _run_merge(env_file, Path("/opt/duban"))
    data = _parse(env_file)
    assert data["APP_ENV"] == "prod"
    assert data["DATA_DIR"] == str(Path("/opt/duban") / "data")
    assert len(data["APP_SECRET"]) == 64
    assert data["BIND_HOST"] == "127.0.0.1" and data["BIND_PORT"] == "8000"
    text = env_file.read_text(encoding="utf-8")
    assert "# WECOM_CORP_ID=" in text and "# APP_BASE_URL=" in text


def test_upgrade_preserves_wecom_domain_secret_and_custom_port(tmp_path):
    env_file = tmp_path / "env"
    env_file.write_text(
        "\n".join([
            "# 运维手写注释",
            "APP_ENV=dev",
            "DATA_DIR=/srv/custom-data",
            "SAMPLES_DIR=/opt/duban/current/samples",
            "APP_SECRET=keep-this-secret",
            "BIND_HOST=0.0.0.0",
            "BIND_PORT=9000",
            "APP_BASE_URL=https://duban.example.com",
            "WECOM_CORP_ID=ww123456",
            "WECOM_AGENT_ID=1000002",
            "WECOM_SECRET=wecom-secret-value",
            "MAX_UPLOAD_MB=50",
        ]) + "\n",
        encoding="utf-8",
    )
    _run_merge(env_file, Path("/opt/duban"))
    data = _parse(env_file)
    # 只强制纠正运行环境，其余配置原样保留
    assert data["APP_ENV"] == "prod"
    assert data["APP_SECRET"] == "keep-this-secret"
    assert data["BIND_HOST"] == "0.0.0.0" and data["BIND_PORT"] == "9000"
    assert data["APP_BASE_URL"] == "https://duban.example.com"
    assert data["WECOM_CORP_ID"] == "ww123456"
    assert data["WECOM_AGENT_ID"] == "1000002"
    assert data["WECOM_SECRET"] == "wecom-secret-value"
    assert data["MAX_UPLOAD_MB"] == "50"
    assert data["DATA_DIR"] == "/srv/custom-data"
    text = env_file.read_text(encoding="utf-8")
    assert "运维手写注释" in text
    assert "APP_ENV=dev" not in text
    assert text.count("APP_ENV=") == 1 and text.count("BIND_PORT=") == 1


def test_explicit_host_port_flags_override_existing_values(tmp_path):
    env_file = tmp_path / "env"
    env_file.write_text("APP_ENV=prod\nBIND_HOST=0.0.0.0\nBIND_PORT=9000\nWECOM_SECRET=s\n", encoding="utf-8")
    _run_merge(env_file, Path("/opt/duban"), host="10.0.0.5", port="8080", host_set="1", port_set="1")
    data = _parse(env_file)
    assert data["BIND_HOST"] == "10.0.0.5" and data["BIND_PORT"] == "8080"
    assert data["WECOM_SECRET"] == "s"
    text = env_file.read_text(encoding="utf-8")
    assert text.count("BIND_HOST=") == 1 and text.count("BIND_PORT=") == 1

def test_dedicated_units_and_installer():
    deploy = SCRIPT.parents[1] / "deploy"
    installer = (deploy / "install.sh").read_text(encoding="utf-8")
    pg = (deploy / "duban-pg.service").read_text(encoding="utf-8")
    web = (deploy / "duban.service").read_text(encoding="utf-8")
    assert "listen_addresses = ''" in installer
    assert "unix_socket_directories = '/run/duban-pg'" in installer
    assert "RuntimeDirectory=duban-pg" in pg and "User=duban_pg" in pg
    assert "User=duban_user" in web and "--host 127.0.0.1 --port 18081" in web
    assert "SHOW data_directory" in installer
    assert installer.index("SHOW data_directory") < installer.index("CREATE ROLE")
    assert installer.index('[[ "$mode" == --install ]]') < installer.index("useradd --system")
    assert "postgresql.service" not in installer
    assert "nginx" not in installer
    assert "enable --now duban-reminders.timer" not in installer


def test_package_excludes_local_data(tmp_path):
    import shutil
    import tarfile

    root = SCRIPT.parents[1]
    shutil.copytree(root / "deploy", tmp_path / "deploy")
    (tmp_path / "app").mkdir()
    for name in ("main.py", "postgres.sql", "schema.sql", ".env", "app.db", "message_log.jsonl"):
        (tmp_path / "app" / name).touch()
    subprocess.run([sys.executable, str(tmp_path / "deploy/package.py")], check=True)
    with tarfile.open(tmp_path / "dist/duban-postgresql.tar.gz") as archive:
        names = set(archive.getnames())
    assert {n for n in names if n.startswith("app/")} == {"app/main.py", "app/postgres.sql", "app/schema.sql"}
    assert {"deploy/duban.service", "deploy/duban-pg.service", "deploy/install.sh"} <= names
