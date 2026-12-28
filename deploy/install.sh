#!/usr/bin/env bash
# First installation only. No shared cluster or proxy changes.
set -euo pipefail
cd "$(dirname "$0")/.."
mode=${1:---check}
[[ "$mode" == --check || "$mode" == --install ]] || exit 2
fail() { echo "$*" >&2; exit 1; }
for cmd in python3 systemctl runuser ss curl useradd getent; do
    command -v "$cmd" >/dev/null || fail "Missing $cmd"
done
python3 -c 'import venv,ensurepip,sys; assert sys.version_info >= (3, 10)' 2>/dev/null || fail "Need Python 3.10+ and python3-venv"
[[ -d /usr/lib/postgresql ]] || fail "PostgreSQL binaries not found"
source_dir=$PWD/deploy
pg=$(find /usr/lib/postgresql -path '*/bin/postgres' -type f | sort -V | tail -1)
[[ -x "$pg" ]] || fail "Missing PostgreSQL"
bin=$(dirname "$pg")
[[ -x "$bin/initdb" && -x "$bin/psql" ]] || fail "Missing PostgreSQL tools"
for path in /opt/duban /var/lib/duban /var/lib/duban-pg /run/duban-pg /etc/duban; do
    [[ ! -e "$path" && ! -L "$path" ]] || fail "Occupied $path"
done
for account in duban_user duban_pg; do
    if getent passwd "$account" || getent group "$account"; then fail "Occupied $account"; fi
done
for unit in duban.service duban-pg.service duban-reminders.service duban-reminders.timer duban-org.service duban-org.timer duban-mdm.service duban-mdm.timer; do
    [[ -f "$source_dir/$unit" ]] || fail "Missing unit $unit"
    [[ $(systemctl show -p LoadState --value "$unit") == not-found ]] || fail "Occupied $unit"
done
listeners=$(ss -H -ltn 'sport = :18081 or sport = :55432')
[[ -z "$listeners" ]] || fail "Port occupied"
[[ -f app/postgres.sql && -f deploy/runtime.txt ]] || fail "Incomplete package"
echo "Preflight OK ($pg)"
[[ "$mode" == --install ]] || exit 0
[[ $EUID == 0 ]] || fail "Run installation as root"
umask 022
for account in duban_user duban_pg; do
    useradd --system --user-group --no-create-home --shell /usr/sbin/nologin "$account"
done
install -d -m 0700 -o duban_pg /var/lib/duban-pg
install -d -m 0700 -o duban_user /var/lib/duban
install -d -m 0755 /opt/duban
install -d -m 0700 /etc/duban
cp -R app /opt/duban/
chmod -R u=rwX,go=rX /opt/duban/app
python3 -m venv /opt/duban/venv
/opt/duban/venv/bin/python -m pip install -r deploy/runtime.txt
(umask 077
 printf 'APP_ENV=prod\nAPP_BASE_URL=https://duban.nyocor.com\nDATA_DIR=/var/lib/duban\nAPP_SECRET=' > /etc/duban/env
 python3 -c 'import secrets; print(secrets.token_hex(32))' >> /etc/duban/env)
cd /opt/duban
runuser -u duban_pg -- "$bin/initdb" -D /var/lib/duban-pg -U duban_pg \
    --auth-local=peer --auth-host=reject --encoding=UTF8 --locale=C
cat >> /var/lib/duban-pg/postgresql.conf <<'PG'
listen_addresses = ''
unix_socket_directories = '/run/duban-pg'
unix_socket_permissions = 0770
port = 55432
shared_buffers = '64MB'
max_connections = 25
PG
sed "s|@POSTGRES@|$pg|" "$source_dir/duban-pg.service" > /etc/systemd/system/duban-pg.service
systemctl daemon-reload
systemctl enable --now duban-pg.service
[[ $(systemctl show -p FragmentPath --value duban-pg.service) == /etc/systemd/system/duban-pg.service ]] || fail "Unexpected PostgreSQL unit"
admin=(runuser -u duban_pg -- env -i "$bin/psql" -X -h /run/duban-pg -p 55432 -U duban_pg -v ON_ERROR_STOP=1)
"${admin[@]}" -d postgres -Atc 'SHOW data_directory' | grep -Fx /var/lib/duban-pg
"${admin[@]}" -d postgres <<'SQL'
CREATE ROLE duban_user LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
CREATE DATABASE duban_db;
REVOKE CONNECT ON DATABASE postgres, template1, duban_db FROM PUBLIC;
GRANT CONNECT ON DATABASE duban_db TO duban_user;
SQL
"${admin[@]}" -d duban_db <<'SQL'
REVOKE ALL ON SCHEMA public FROM PUBLIC;
CREATE SCHEMA duban AUTHORIZATION duban_user;
SQL
install -m 0644 "$source_dir/duban.service" /etc/systemd/system/duban.service
install -m 0644 "$source_dir/duban-reminders.service" /etc/systemd/system/duban-reminders.service
install -m 0644 "$source_dir/duban-reminders.timer" /etc/systemd/system/duban-reminders.timer
install -m 0644 "$source_dir/duban-org.service" "$source_dir/duban-org.timer" /etc/systemd/system/
install -m 0644 "$source_dir/duban-mdm.service" "$source_dir/duban-mdm.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now duban.service
curl --noproxy '*' -fsS --retry 12 --retry-delay 1 --retry-connrefused http://127.0.0.1:18081/healthz
echo "Local installation complete. Proxy and reminder timer unchanged."
