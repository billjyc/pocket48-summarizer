# 生产部署说明（腾讯云轻量 · Mobile API + Nginx）

适用环境：`api.snh48stats.top`，`pocket48-mobile-api.service` + `pocket48-mobile-worker.service`，独立 Release 目录，服务账户 `pocket48:pocket48`。

约定变量（按实际值替换，不要把真实 Token 写进 shell 历史或仓库）：

```sh
R=/opt/pocket48-mobile/releases/<sha>        # 当前运行 Release（由 systemd 解析确认）
T=/opt/pocket48-mobile/ops-tools/<sha>       # 含本次修复的运维工具目录（可等于 $R）
```

> 本文件中的命令**尚未在生产执行**，属于待所有者授权的操作步骤，不代表已通过生产验证。

## 1. 获取修复版本

```sh
# 以非特权账户获取仓库变更（不要在生产机器上修改受管单元）
git fetch --all --tags
git log --oneline -5 origin/fix/release-03-final-ops-install
```

确认分支包含 FIX-01..FIX-05 的提交（见 PR 描述）。

## 2. 是否需要重新构建应用 Release

- 依赖与打包无变化，**不需要重新构建依赖或镜像**。
- 本次修改包含 `scripts/install_mobile_ops.py`、`scripts/check_mobile_deploy.py`、`scripts/mobile_prod_preflight.py`、`src/pocket48_summarizer/ops_preflight.py` 与部署文档；其中 `ops_preflight.py` 是脚本运行时从 `src/` 导入的模块，因此**建议随下一次常规 Release 一起发布**。
- 运维安装本身不要求切换运行中的 Release：可以用包含修复的工具目录 `$T` 的 venv python 执行安装脚本，不影响正在运行的 API/Worker。

## 3. 选择最小影响的部署方式

优先方案（最小影响）：

1. 按常规流程准备包含修复的新 Release 目录与 `<release>/.venv`（仅构建/安装依赖，**不切换** systemd drop-in，不重启服务）。
2. 用新 Release 的 venv 与脚本执行第 4–18 步。
3. 运维组件完成后再按常规发布节奏切换应用 Release（切换与重启属于独立发布决策，不在本任务范围内）。

回退方式：任何一步失败按第 18 步回滚；切换过应用 Release 的情况另用 `scripts/rollback_mobile_release.py`（与数据库恢复分离）。

## 4. 安装前安全预检（只读）

```sh
# 只读预检：数据库路径、Release、服务状态、健康、证书、付费门禁、备份、门禁
sudo -u pocket48 "$R/.venv/bin/python" "$R/scripts/mobile_prod_preflight.py" --json

# 部署后严格检查（安装完成后再次执行；现在用于记录基线）
sudo -u pocket48 "$R/.venv/bin/python" "$R/scripts/check_mobile_deploy.py" \
  --expected-release <sha> --venv-dir "$R/.venv" --json
```

要求：`status=ok`（或仅有已确认的 warnings）、release 与当前运行版本一致、API/Worker `active`、`missing_configuration=[]`、`worker_enabled=false`、付费门禁关闭。

## 5. Dry-run 与计划核对

```sh
sudo "$T/.venv/bin/python" "$T/scripts/install_mobile_ops.py" \
  --release-dir "$R" --dry-run --json
```

核对 `plan.files` 中每个条目：

| 类型 | 期望 owner | 期望 mode |
| --- | --- | --- |
| systemd service / timer | `root:root` | `0644` |
| `/usr/local/lib/pocket48-mobile/*` | `root:root` | `0755` |
| `/etc/pocket48-mobile`（配置目录） | `root:pocket48` | `0750` |
| `/etc/pocket48-mobile/ops-monitor.env` | `root:pocket48` | `0640` |
| `/var/backups`（共享父目录） | `root:root` | `0755` |
| `/var/backups/pocket48-ops-installer`（安装事务） | `root:root` | `0700` |
| `/var/backups/pocket48-mobile`（日常 SQLite 备份） | `pocket48:pocket48` | `0750` |

并核对 `plan.directories`：`/var/backups` 需 `root:root 0755`（仅 traverse，服务不可写）；`/var/backups/pocket48-mobile` 与 `/var/lib/pocket48-mobile/ops-monitor` 需 `pocket48:pocket48 0750`、`writable_by_service=true`；`/var/backups/pocket48-ops-installer` 需 `root:root 0700`、`writable_by_service=false`；`/etc/pocket48-mobile` 需 `root:pocket48 0750`、`writable_by_service=false`（服务可 traverse/读，不可写）；任一目录的所有者/权限与策略不符时安装会 fail closed，错误信息包含实际 `uid:gid mode` 与预期策略。

## 6. 正式安装（暂不启用 Timer）

```sh
sudo "$T/.venv/bin/python" "$T/scripts/install_mobile_ops.py" --release-dir "$R" --json
```

期望 `status=installed`（无变化时 `unchanged`）、`verified.problems=[]`、`backup_dir` 指向 `/var/backups/pocket48-ops-installer/ops-install-<ts>-<id>`。脚本会：

- 不覆盖 `/etc/pocket48-mobile/app.env` 与已存在的 `ops-monitor.env` 内容；
- 把旧版安装器遗留的 `pocket48` 所有单元/脚本标为 `repaired` 并纠正所有权；
- 失败的写入/启用按 manifest 自动回滚（内容 + UID/GID + mode + 新建目录 + Timer 状态）。

## 7. 检查文件所有权及权限

```sh
ls -l /etc/systemd/system/pocket48-ops-* /etc/systemd/system/pocket48-mobile-backup.*
ls -l /usr/local/lib/pocket48-mobile/
ls -ld /etc/pocket48-mobile /var/lib/pocket48-mobile/ops-monitor
ls -l /etc/pocket48-mobile/ops-monitor.env
```

期望：单元 `root root 0644`、脚本 `root root 0755`、env `root pocket48 0640`、状态目录 `pocket48 pocket48 0750`。任何不一致都视为失败并按第 18 步处理。

## 8. 安全配置 Metrics Token

```sh
umask 077
TOKEN=$(openssl rand -hex 32)                 # 不回显到终端记录
printf '%s\n' "$TOKEN" | sudo tee /etc/pocket48-mobile/.metrics-token.tmp >/dev/null
sudo chown root:pocket48 /etc/pocket48-mobile/.metrics-token.tmp
sudo chmod 0640 /etc/pocket48-mobile/.metrics-token.tmp
# 用编辑器把同一值写入 app.env（OPS_METRICS_ENABLED=true、OPS_METRICS_TOKEN=...）
# 与 ops-monitor.env（同值 OPS_METRICS_TOKEN），保存后删除临时文件
sudo rm -f /etc/pocket48-mobile/.metrics-token.tmp
unset TOKEN
```

要求：Token 只出现在 `0640 root:pocket48` 的配置文件中；不要用 `echo` 直接写入命令历史，不要提交到仓库，不要贴进聊天记录。启用 Metrics 属于付费/告警策略变更，需所有者批准。

## 9. 首次执行 SQLite Backup service

```sh
sudo systemctl start pocket48-mobile-backup.service
sudo systemctl status pocket48-mobile-backup.service --no-pager
```

使用 systemd service（而不是直接调用脚本）以确保加载 `EnvironmentFile=/etc/pocket48-mobile/app.env`、`POCKET48_BACKUP_DIR`、`UMask=0077` 与 `ReadWritePaths` 沙箱。

## 10. 验证备份完整性、SHA-256 与成功标记

```sh
sudo ls -l /var/backups/pocket48-mobile | tail
sudo cat /var/backups/pocket48-mobile/last-success.json
BACKUP=$(sudo python3 -c 'import json;print(json.load(open("/var/backups/pocket48-mobile/last-success.json"))["filename"])')
sudo sha256sum "/var/backups/pocket48-mobile/$BACKUP"
sudo "$R/.venv/bin/python" "$R/scripts/ops_restore.py" verify \
  --backup "/var/backups/pocket48-mobile/$BACKUP" \
  --migrations-dir "$R/src/pocket48_summarizer/migrations" --json
```

要求：`integrity=ok`、`sha256` 与实际文件一致、`size_bytes` 一致、文件权限 0600、服务退出码 0。日常备份目录应为 `pocket48:pocket48 0750`（安装器负责创建/校验）；安装事务备份位于独立的 `/var/backups/pocket48-ops-installer`（`root:root 0700`），两者不得合并。

## 11. 首次执行 Ops Monitor service

```sh
sudo systemctl start pocket48-ops-monitor-mobile.service
sudo systemctl status pocket48-ops-monitor-mobile.service --no-pager
sudo journalctl -u pocket48-ops-monitor-mobile.service -n 50 --no-pager
```

要求：退出码 0、无配置错误、状态文件写入 `/var/lib/pocket48-mobile/ops-monitor/`、日志中无 Token/签名 URL。

## 12. 首次执行 Ops Deadman service

```sh
sudo systemctl start pocket48-ops-deadman-mobile.service
sudo systemctl status pocket48-ops-deadman-mobile.service --no-pager
```

要求：退出码 0；未配置外部 Watchdog 时 `external_watchdog=not_configured_pending_authorization`（属于已知待授权项，不是故障）。

## 13. 启用三个 Timer

```sh
# 方式一：交给安装器（按实际 Timer 状态决定 enable/start，不会重复启动）
sudo "$T/.venv/bin/python" "$T/scripts/install_mobile_ops.py" --release-dir "$R" --enable --json

# 方式二：手工
sudo systemctl daemon-reload
sudo systemctl enable --now pocket48-ops-monitor-mobile.timer \
  pocket48-ops-deadman-mobile.timer pocket48-mobile-backup.timer
```

## 14. 验证 Timer 调度与运行状态

```sh
sudo systemctl list-timers 'pocket48-*' --no-pager
sudo systemctl is-enabled pocket48-ops-monitor-mobile.timer pocket48-ops-deadman-mobile.timer pocket48-mobile-backup.timer
sudo systemctl is-active  pocket48-ops-monitor-mobile.timer pocket48-ops-deadman-mobile.timer pocket48-mobile-backup.timer
```

期望调度：备份 `每天 03:30 Asia/Shanghai`（随机延迟最多 20 分钟，保留 14 天）、Monitor 每分钟、Deadman 每 2 分钟。连续两个周期后检查 `journalctl -u pocket48-ops-monitor-mobile.service -n 20` 无重复/异常。

## 15. 告警渠道配置与真实投递验证（待所有者授权）

`/etc/pocket48-mobile/ops-monitor.env` 中设置：

```sh
OPS_ALERT_WEBHOOK_URL=<HTTPS webhook>
OPS_ALERT_WEBHOOK_HEADER=Authorization
OPS_ALERT_WEBHOOK_TOKEN=<仅写入 0640 配置文件>
OPS_ALERT_OWNER=<真实负责人，待所有者确认>
```

验证方式（不改变业务状态）：

1. 建立维护静默文件，避免污染真实告警：`sudo install -m 0640 -o pocket48 -g pocket48 /dev/null /run/pocket48-mobile/ops-maintenance`（验证完删除）。
2. 触发一次隔离演练而非生产故障：`sudo -u pocket48 OPS_ALERT_WEBHOOK_URL=... "$R/.venv/bin/pocket48-ops-monitor" --dry-run --print-summary`（`--dry-run` 不发送、不落状态，仅确认配置可解析）。
3. 真实送达验证需要可用的接收渠道与负责人，**未获授权前不得把“已送达”写入验收结论**；当前预检只会报告 `not_configured`。

## 16. 外部 Watchdog（整机失联覆盖，待授权）

本机 deadman 无法覆盖整机断网/宕机。需要外部监控服务对 `https://api.snh48stats.top/healthz` 或 deadman ping URL 探测：

1. 由所有者选择服务并提供 URL/Token（本仓库不预置付费服务）。
2. 写入 `/etc/pocket48-mobile/ops-monitor.env`：`OPS_EXTERNAL_WATCHDOG_PING_URL=<URL>`、`OPS_EXTERNAL_WATCHDOG_TOKEN=<可选>`。
3. 验证：`sudo systemctl start pocket48-ops-deadman-mobile.service`，确认 deadman 摘要不再返回 `not_configured_pending_authorization`，并在外部平台确认真实收到心跳与失联告警。
4. 未完成上述步骤前，预检输出 `external_watchdog=not_configured_pending_authorization`，不得宣称整机失联覆盖完成。

## 17. 最终严格生产预检

```sh
sudo -u pocket48 "$R/.venv/bin/python" "$R/scripts/mobile_prod_preflight.py" --json
sudo -u pocket48 "$R/.venv/bin/python" "$R/scripts/check_mobile_deploy.py" \
  --expected-release <sha> --venv-dir "$R/.venv" --json
sudo "$T/.venv/bin/python" "$T/scripts/install_mobile_ops.py" --release-dir "$R" --dry-run --json
```

要求：`status=ok`、`errors=[]`、`venv_source` 与生产实际一致、安装器 dry-run 全部 `unchanged`（无待变更项）、Timer 均 `enabled+active`、备份标记新鲜且 SHA-256 校验通过。

## 18. 安装失败后的安全回滚

自动回滚（安装器已内置）：写入/启用失败时脚本按 manifest 逆序恢复文件内容、UID/GID、mode、删除本次新建文件与空目录、恢复 Timer 原始 enabled/active，并输出：

- `status=failed_rolled_back`：已完整回滚，可修复原因后重试；
- `status=rollback_failed`：回滚不完整，输出 `manual_recovery`，必须人工按提示恢复后再操作，禁止继续启用 Timer。

手工回滚：

```sh
# 回退某次安装（内容 + 所有权 + 权限 + 新建文件/空目录 + Timer 状态）
sudo "$T/.venv/bin/python" "$T/scripts/install_mobile_ops.py" \
  --rollback /var/backups/pocket48-ops-installer/ops-install-<ts>-<id>

# 仅移除运维单元与备份脚本副本（保留 ops-monitor.env 与监控状态供审计）
sudo systemctl disable --now pocket48-ops-monitor-mobile.timer \
  pocket48-ops-deadman-mobile.timer pocket48-mobile-backup.timer
sudo "$T/.venv/bin/python" "$T/scripts/install_mobile_ops.py" --uninstall
sudo systemctl daemon-reload
```

回滚边界：安装器不回滚业务数据库、`app.env`、Nginx 配置；应用 Release 回滚使用 `scripts/rollback_mobile_release.py`，数据库恢复使用 `scripts/ops_restore.py`（需独立审批）。

## 附：本次修复对生产的影响

| 问题 | 结论 |
| --- | --- |
| 是否需要重新构建应用 Release | 不需要重建依赖/镜像；建议随下一次常规 Release 发布，运维安装可在现有 Release 上执行 |
| 是否需要重启 API / Worker | 不需要（仅安装/校验 systemd 单元与运维脚本，不修改 API/Worker 单元） |
| 是否修改调度策略 | 否（备份 03:30 + 随机延迟 ≤20 分钟、Monitor 每分钟、Deadman 每 2 分钟、保留 14 天） |
| 是否修改数据库/业务配置 | 否 |
| 剩余待授权项 | 真实告警渠道与负责人、Metrics Token 启用、外部 Watchdog、首次生产安装与 Timer 启用 |
