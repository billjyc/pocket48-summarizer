# 当前生产架构运维交付（腾讯云轻量 · Mobile API + Nginx）

本目录是 **当前正式生产架构** 的运维模板；`deploy/Caddyfile`、`deploy/systemd/pocket48-web@.service` 等属于历史 Caddy 蓝绿兼容配置，仅作为 legacy profile 保留，不要用于当前生产迁移或重装。

## 架构基线

- 域名：`api.snh48stats.top`（`deploy/domain.env`）
- 反向代理：现有 Nginx（`/etc/nginx/conf.d/pocket48-api.conf`、证书目录 `/etc/nginx/ssl/pocket48-api/`）；本交付不替换、不修改 Nginx。
- API：`pocket48-mobile-api.service`，监听 `127.0.0.1:18082`，`worker_enabled=false`
- Worker：独立 `pocket48-mobile-worker.service`（单实例）
- 根目录：`/opt/pocket48-mobile`；源码 `/opt/pocket48/source`；发布目录 `/opt/pocket48-mobile/releases/<sha>`
- 配置：`/etc/pocket48-mobile/app.env`（`DATA_DIR`/`DATABASE_NAME` 决定真实数据库路径）
- 数据/备份/运行：`/var/lib/pocket48-mobile`、`/var/backups/pocket48-mobile`、`/run/pocket48-mobile`
- 服务账户：`pocket48`
- 当前付费基线：`MOBILE_ANALYSIS_ENABLED=false`、`MOBILE_HIGHLIGHTS_ENABLED=false`、`MOBILE_HIGHLIGHT_REANALYSIS_ENABLED=false`、`MOBILE_UPLOAD_ONLY_ENABLED=true`、`MOBILE_SINGLE_JOB_GATE_ENABLED=true`

实际数据库文件名、当前运行 Release、systemd drop-in 内容必须由预检脚本只读确认，不在模板中猜测。

## 交付文件

| 文件 | 用途 |
| --- | --- |
| `scripts/mobile_prod_preflight.py` | 生产只读预检（app.env/数据库/Release/服务/心跳/健康/Nginx 证书/付费门禁/备份/门禁） |
| `scripts/check_mobile_deploy.py` | 部署后健康检查（严格检查 health、release、API/Worker、心跳） |
| `scripts/install_mobile_ops.py` | 增量安装/升级运维配置；保留现有配置，支持 `--dry-run`、幂等、失败回滚与 `--rollback` |
| `scripts/backup-sqlite.sh` | SQLite 在线备份（WAL 一致、完整性/外键、sha256 标记、共享操作锁、`/var/backups/pocket48-mobile`） |
| `scripts/ops_restore.py` | 恢复校验/差异审计/安全恢复（生产/隔离/未知目标分类、独占锁、写入方停止确认、持久安全门禁、分阶段结果） |
| `scripts/rollback_mobile_release.py` | 应用 Release 回滚（保留数据库/账本/门禁，先校验 schema 兼容，切换 API/Worker systemd drop-in 并核验） |
| `scripts/ops_deadman.py` | 独立于主监控 timer 的轻量 dead-man 检查；外部探测未配置时标记待授权 |
| `deploy/production-mobile/ops-monitor-mobile.env.example` | Mobile API 监控配置模板 |
| `deploy/production-mobile/systemd/*.template`、`*.timer` | Mobile 监控/Deadman/备份 systemd 单元模板（安装脚本按实际 Release 渲染） |

## 增量安装（需所有者授权，本轮未在生产执行）

```bash
# 1) 只读预检（不会修改任何文件）
sudo -u pocket48 /opt/pocket48-mobile/.venv/bin/python \
  /opt/pocket48/source/scripts/mobile_prod_preflight.py --json

# 2) 确认应用 Release 包含本次代码并处于预期 SHA
# 3) 安装运维配置（只写 pocket48-ops-*、pocket48-mobile-backup*、备份脚本副本；不动 Nginx/其他服务）
sudo /opt/pocket48-mobile/.venv/bin/python /opt/pocket48/source/scripts/install_mobile_ops.py \
  --release-dir /opt/pocket48-mobile/releases/<sha> --dry-run
sudo /opt/pocket48-mobile/.venv/bin/python /opt/pocket48/source/scripts/install_mobile_ops.py \
  --release-dir /opt/pocket48-mobile/releases/<sha>
# 4) 编辑 /etc/pocket48-mobile/ops-monitor.env（webhook、owner、metrics token、阈值），
#    在 app.env 开启 OPS_METRICS_ENABLED=true 与同值 OPS_METRICS_TOKEN（需所有者批准）
# 5) 手动启用 timer（安装脚本默认不启用）
sudo systemctl daemon-reload
sudo systemctl enable --now pocket48-ops-monitor-mobile.timer pocket48-ops-deadman-mobile.timer pocket48-mobile-backup.timer
```

幂等：重复执行且目标 Release/模板未变化时报告 `status=unchanged` 且不重写文件；Release 变化时重新渲染 unit（备份旧文件到 `/var/backups/pocket48-mobile/ops-install-<ts>/`）。失败时脚本自动按本次 manifest 回滚已写文件并退出非零。

撤销/回退运维配置：

```bash
sudo /opt/pocket48-mobile/.venv/bin/python /opt/pocket48/source/scripts/install_mobile_ops.py --rollback /var/backups/pocket48-mobile/ops-install-<ts>
# 或仅移除运维单元与备份脚本副本（保留 ops-monitor.env 与监控状态供审计）：
sudo /opt/pocket48-mobile/.venv/bin/python /opt/pocket48/source/scripts/install_mobile_ops.py --uninstall
```

脚本使用已知生产虚拟环境 `/opt/pocket48-mobile/.venv`（不假设 `/opt/pocket48/source/.venv` 存在），不打印 `app.env` 内容、不修改 Nginx 配置或其他 systemd 服务。

## 应用版本回滚（与数据库恢复分离）

```bash
# 必须保留当前数据库/账本/授权/恢复安全门禁；先做 schema 兼容性只读校验
sudo /opt/pocket48-mobile/.venv/bin/python /opt/pocket48/source/scripts/rollback_mobile_release.py \
  --target-release /opt/pocket48-mobile/releases/<previous-sha> \
  --health-url https://api.snh48stats.top/healthz --confirm
```

- 仅当当前库 `schema_migrations` 均为目标 Release 已知迁移时允许应用回滚；若存在目标 Release 不识别的新迁移或数据库损坏，脚本拒绝并提示进入独立数据库灾难恢复流程（`ops_restore.py`）。
- 回滚只备份/更新 API/Worker 的 systemd drop-in（`zz-pocket48-release-path.conf`）并重启服务，校验 `/healthz` release/`missing_configuration`/API+Worker 状态；不修改数据库、账本、一次性授权或付费门禁。
- 失败时恢复备份 drop-in 并尝试重启原 Release；报告 `failed_rollback_restored` 或 `failed_rollback_unknown`。
- 数据库灾难恢复使用 `scripts/ops_restore.py restore`（见 `deploy/OPERATIONS-RUNBOOK.md` §3），需要 `--confirm-production`、差异审计、灾难恢复授权与人工外部对账。

## 外部 watchdog（待所有者授权）

`pocket48-ops-deadman-mobile.timer` 可与主监控 timer 互相独立地发现“本机主监控停止/过期”。如果整台服务器断网或宕机，本机 deadman 也无法发出告警；必须在外部监控服务配置对 `https://api.snh48stats.top/healthz` 或 deadman ping URL 的探测。模板中的 `OPS_EXTERNAL_WATCHDOG_PING_URL` 默认为空，预检输出 `external_watchdog=not_configured_pending_authorization`，在所有者配置外部接收端前不得宣称整机失联覆盖完成。
