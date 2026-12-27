# 督办首次部署

适用于 Ubuntu、systemd、Python 3.10 以上及已安装的 Ubuntu PostgreSQL 服务端软件。使用已安装的二进制程序创建独立实例，无需修改现有 PostgreSQL 实例。数据库账号使用本机 peer 认证。数据库没有 TCP 监听。两套系统仍共用机器的 CPU、内存和磁盘，需保留资源余量。

| 用途 | 督办专用资源 |
| --- | --- |
| 应用 | duban.service，系统账号 duban_user，127.0.0.1:18081 |
| 数据库 | duban-pg.service，系统账号 duban_pg，/run/duban-pg，套接字编号 55432 |
| 库及权限 | duban_db，业务角色 duban_user，模式 duban |
| 程序及配置 | /opt/duban，/etc/duban/env |
| 附件及数据库文件 | /var/lib/duban，/var/lib/duban-pg |
| 消息 | duban-reminders.timer，默认未启动 |

打包使用 python deploy/package.py。将生成的压缩包解压到新的临时目录，在解压根目录运行下列命令。第一行只检查，第二行会新建账号、目录、实例、服务并安装依赖。首次安装前确认服务器能访问可信 Python 软件源。只支持全新安装，检测到占用会停止。部分安装失败时先检查已生成的督办资源，禁止覆盖式重跑。

```bash
sudo bash deploy/install.sh --check
sudo bash deploy/install.sh --install
curl -fsS http://127.0.0.1:18081/healthz
```

运行结果应为 prod，dev_mode 为 false。首次只初始化四类事项。不会复制演示数据、现有 SQLite 文件或其他系统的业务数据。需要保留真实历史记录时，先另行迁移和核对数据再切换。

## 联调

仅将 duban.nyocor.com 的反向代理指向 127.0.0.1:18081，保留原 Host 和 HTTPS 转发头。先确认实际 TLS 终止和代理位置。安装脚本不会更改任何站点、证书或防火墙。变更前后分别核对档案域名和督办域名的响应。

由管理员在 /etc/duban/env 填写 WECOM_CORP_ID、WECOM_AGENT_ID、WECOM_SECRET，按需增加 WECOM_CONTACT_SECRET。保持文件权限 0600。重启督办后同步通讯录，把下方 USERID 换成首位管理员的企微成员标识。核对主办、协办只知会、复核权限和消息接收人后再启用提醒。

```bash
sudo systemctl restart duban.service
sudo systemd-run --wait --pipe --collect -p User=duban_user -p WorkingDirectory=/opt/duban -p EnvironmentFile=/etc/duban/env /opt/duban/venv/bin/python -m app.jobs sync-org
sudo systemd-run --wait --pipe --collect -p User=duban_user -p WorkingDirectory=/opt/duban -p EnvironmentFile=/etc/duban/env /opt/duban/venv/bin/python -m app.db grant-admin USERID
```

管理员授权后，重新执行上方同步命令并核对 active_admins 至少为 1。核实试用人员与各部门负责人、经办候选、协办知会人、战略经营部和高管只读范围。首次同步成功不代表角色和消息接收人正确。检查历史待发及失败重试消息后，才启用本页末尾的两个定时器。

## 停用及备份

先撤回督办域名的代理变更。用下列命令停用督办，保留数据库和附件。禁止对共享的 postgresql.service 或其他应用执行批量停止、重启或删除。升级前停止应用和提醒，保持督办实例运行，在受限备份目录用匹配版本的 pg_dump 导出并同时备份附件、配置和程序。恢复须先在临时环境验证。

```bash
sudo systemctl disable --now duban-reminders.timer
sudo systemctl stop duban-reminders.service
sudo systemctl disable --now duban.service
sudo -u duban_pg pg_dump -h /run/duban-pg -p 55432 -Fc duban_db > duban.dump
sudo systemctl disable --now duban-pg.service
```

## 每日通讯录同步

完成上述授权与核对后，再启用每日同步和消息任务。

```bash
sudo systemctl enable --now duban-org.timer
sudo systemctl enable --now duban-reminders.timer
```

每天北京时间 02:00 拉取可见通讯录，停机错过时补跑。首次安装仅安装定时器，避免在未配置或未核对授权范围时启动。已有部署需一并更新程序、数据库结构和两个 duban-org 单元，完成 daemon-reload。用 journalctl -u duban-org.service 检查同步结果。紧急调岗或离职时由运维立即执行 sudo systemctl start duban-org.service 并核对交接。

- 非空通讯录漏掉全部现有管理员时，系统保留上次结果，暂停定时消息任务。核实可见范围。若管理员确已离职，立即在企微撤销其访问并由运维为已同步的在职成员授权。重新同步成功后解除暂停，先检查旧队列再恢复定时发送。
- 企微明确停用某成员，仍按原规则撤权。部分可见范围缩小时，未列入的成员也可能被停用。若管理员人数降至 0，生产消息任务停止发送。使用 grant-admin 授权并核对权限，避免误将离职人员重新授权。
- 以上保护不会自动确认负责人或检查试用名单完整性。同步失败时保留的是上次成功的权限快照，不能据此认定已完成今天的离职交接。
