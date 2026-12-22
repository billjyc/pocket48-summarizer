# Pocket48 Backend 运维与发布运行手册（RELEASE-03）

本手册覆盖生产域名配置、监控告警、备份恢复和蓝绿回滚。所有阈值、负责人和接收渠道中标注为“建议默认值 / 待所有者确认”的项目，必须在正式发布前由项目所有者确认；本仓库不含任何生产密钥、真实通知地址或个人联系方式，生产操作需另行授权。

## 1. 统一生产域名（Issue #159）

### 1.1 配置来源与校验

- 唯一来源：`deploy/domain.env`
  - `PUBLIC_DOMAIN=api.snh48stats.top`
  - `PUBLIC_BASE_URL=https://api.snh48stats.top`
- 一致性消费方：
  - `deploy/Caddyfile` 站点块：`{$PUBLIC_DOMAIN:api.snh48stats.top}`；`scripts/install-server.sh` 写入 `/etc/systemd/system/caddy.service.d/pocket48-domain.conf` 并安装 `/etc/pocket48-summarizer/domain.env`。
  - `deploy/app.env.example`：`TRUSTED_HOSTS=api.snh48stats.top,127.0.0.1,localhost`（生产 `/etc/pocket48-summarizer/app.env` 需由所有者同步，否则 Host 校验与健康检查会失败并阻止部署）。
  - `scripts/deploy-common.sh`：部署/回滚槽位健康检查（`Host: $PUBLIC_DOMAIN`）与公网健康检查（`https://$PUBLIC_BASE_URL/healthz`，`--proto '=https' --tlsv1.2`，默认系统 CA 校验证书，禁止 `-k`，带连接/总超时，校验 `status=ok`、`release`、`worker_enabled=false`、`missing_configuration=[]`；任一不满足非零退出）。
  - `scripts/github-actions-deploy-command.sh`：复用 `deploy-common.sh` 的 `public_health_check`。
  - `.github/workflows/deploy-production.yml`：`environment.url` 与部署摘要使用 `vars.PRODUCTION_URL || 'https://api.snh48stats.top'`，校验必须为 HTTPS 且不含 query/userinfo。
  - `scripts/check_deployment_config.py`：CI 与发布前一致性门禁，拒绝旧域名重新进入现行部署配置。

### 1.2 旧域名 `p48.ruokezhang.com` 用途盘点

| 位置/用途 | 处理 |
| --- | --- |
| Backend `deploy/Caddyfile`、`deploy/app.env.example`、`.github/workflows/deploy-production.yml`、`scripts/deploy-common.sh`、`scripts/github-actions-deploy-command.sh`、`scripts/traffic_report.py`、`deploy/README.md` 部署步骤 | 已改为统一来源 `api.snh48stats.top` |
| Backend `deploy/README.md` 历史说明 | 仅保留历史/兼容说明，不作为现行配置 |
| Backend 导出水印/分享海报（`media/layouts.py`、`templates/job.html`、`static/report.js` 等）与 `tests/test_clip_overlays.py` | 产品品牌/历史内容用途，非部署配置；本轮保留，若需改名由所有者另行决定 |
| Android `docs/management/release/*`、`ue-final/*` 审计文档与历史证据 | 历史审计记录保留；现行发布文档已同步为 `api.snh48stats.top` |
| 兼容入口 | 默认不启用；如所有者需要兼容旧链接，须显式增加 DNS 与 `TRUSTED_HOSTS`，并重新运行 `scripts/check_deployment_config.py`（当前门禁会阻止旧域名进入现行配置） |

### 1.3 可重复检查命令

```bash
python3 scripts/check_deployment_config.py
bash -n scripts/deploy-common.sh scripts/github-actions-deploy-command.sh scripts/install-server.sh
.venv/bin/python -m pytest -q tests/test_deployment_domain.py tests/test_deploy_common.py tests/test_proxy_https.py
```

覆盖：配置渲染/一致性、HTTPS 与 Host 校验、代理信任边界、成功响应、超时、自签证书错误、5xx 异常状态码、release 版本不匹配、`missing_configuration` 非空、无效域名配置失败退出。

## 2. 监控与告警（Issue #160）

### 2.1 采集方式

由 `pocket48-ops-monitor`（`src/pocket48_summarizer/ops_monitor.py`）只读采集，systemd timer `pocket48-ops-monitor.timer` 每分钟运行一次（`Persistent=true`）。采集不修改业务数据库，不记录路径、查询串、Token、签名 URL、原始音频、转写文本或用户素材。

- API 可用性/延迟：探测 `OPS_HEALTH_URL`（HTTPS + 证书校验）。
- API 错误率/P95 延迟：应用侧 `GET /metrics`（`OPS_METRICS_ENABLED=true` 且配置 `OPS_METRICS_TOKEN`，需在 `app.env` 与 `ops-monitor.env` 保持一致；默认关闭），监控按 `OPS_API_WINDOW_SECONDS` 滑动窗口计算 5xx/4xx 比例与 P95 上界。聚合指标不含路径、查询串或用户数据。
- Worker 心跳：Worker 进程每 15 秒原子写入 `MAINTENANCE_DIR/worker-heartbeat`（或 `mobile-worker-heartbeat`），正常退出删除；同时读取 systemd `ActiveState`、ready 文件与 `worker-maintenance`。
  - 正常空闲：systemd active、心跳新鲜、队列无积压。
  - 主动关闭/维护：存在 `worker-maintenance` 或 `ops-maintenance` 文件时，抑制 `worker_unhealthy` / `worker_heartbeat_stale` / `queue_backlog`（P0 永不抑制，不发送恢复通知直到底层状态真实变化）。
  - 进程失联：systemd inactive/failed 且无维护标记（`reason=process_lost`），或 active 但心跳超过阈值（`worker_heartbeat_stale`）。
- 队列积压：只读查询 `jobs(status='queued')` 与 `mobile_jobs(state='queued')` 的数量与最久等待。
- 数据库：SQLite `mode=ro` + `PRAGMA query_only=ON` 单快照；`PRAGMA quick_check`、WAL 文件大小。
- 磁盘：数据目录与备份目录所在分区使用率/剩余空间。
- 备份时效与有效性：读取备份目录 `last-success.json`（`backup-sqlite.sh` 成功且校验通过后原子写入），缺失时回退到最新 `pocket48-*.sqlite3` 文件时间；检查文件大小与标记 integrity。
- AI 调用结果未知与预算异常：只读查询 `mobile_budget` / `mobile_budget_calls`（未释放 UNKNOWN 冻结，不修改账本）。
- 监控自身中断：下一次运行发现 `last_run_ms` 间隔超过阈值时触发 `monitor_interrupted`；状态文件损坏触发 `monitor_state_corrupt` 并重置。若 timer 永久停止且不再恢复，需要外部 watchdog 或人工巡检 `systemctl list-timers pocket48-ops-monitor.timer` 发现（当前未配置外部 watchdog，属待所有者确认项）。

### 2.2 信号、窗口、阈值、级别与恢复（默认值待所有者确认）

| 信号/告警 key | 采集位置 | 窗口/持续 | 默认阈值 | 级别 | 恢复条件 | 处置步骤 | 负责人 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `api_unavailable` | `/healthz` | 每次 1 分钟 | 非 200 / `status!=ok` / `missing_configuration` 非空 / 超时 / TLS 错误 / 非法 JSON | P0 | 恢复 200 且字段正常 | 检查 Caddy/槽位/磁盘/日志；按回滚手册处理 | 待所有者指定（默认 `unassigned`） |
| `api_version_mismatch` | `/healthz.release` 与 active slot 软链 | 每次 | release 不一致 | P1 | 一致 | 核对 active-slot、Worker 软链与发布记录 | 待所有者指定 |
| `api_latency_high` | `/healthz` 探测耗时 | 每次 | > 2000 ms | P1 | 低于阈值 | 排查 DB/供应商/资源 | 待所有者指定 |
| `api_p95_latency_high` | `/metrics` 延迟桶 | 300 s 窗口，≥20 请求 | P95 上界 > 2000 ms | P1 | 低于阈值 | 同上 | 待所有者指定 |
| `api_5xx_rate_high` | `/metrics` 状态计数 | 300 s 窗口，≥20 请求 | 5xx 比例 > 5% | P0 | 低于阈值 | 立即止血/评估回滚 | 待所有者指定 |
| `api_4xx_rate_high` | `/metrics` 状态计数 | 300 s 窗口，≥20 请求 | 4xx 比例 > 25% | P2 | 低于阈值 | 检查客户端/限流/鉴权 | 待所有者指定 |
| `api_metrics_unavailable` | `/metrics` | 每次 | 404/鉴权失败/超时/非法结构 | P1 | 恢复 200 且结构有效 | 检查 `OPS_METRICS_ENABLED`/Token/发布版本 | 待所有者指定 |
| `worker_unhealthy` | systemd + ready/heartbeat + maintenance | 每次 | inactive/failed（无维护）或缺少心跳/就绪 | P1 | active 且心跳/就绪恢复 | 检查 Worker 日志、队列、磁盘；必要时重启或回滚 | 待所有者指定 |
| `worker_heartbeat_stale` | heartbeat 文件 | 每次 | 年龄 > 120 s | P1 | 心跳恢复 | 检查进程是否卡死/失联，必要时重启 Worker | 待所有者指定 |
| `queue_backlog` | SQLite jobs/mobile_jobs | 每次 | 排队 > 20 或最久等待 > 900 s | P1 | 数量与等待恢复 | 检查 Worker/供应商/磁盘 | 待所有者指定 |
| `database_unhealthy` | SQLite `quick_check`/只读打开 | 每次 | 缺失/不可读/被锁/quick_check 失败 | P0 | 检查通过 | 停止写入、评估恢复最近备份（需批准） | 待所有者指定 |
| `database_wal_large` | `*.sqlite3-wal` | 每次 | > 256 MiB | P2 | 低于阈值 | 检查长事务与 checkpoint | 待所有者指定 |
| `disk_space_low` | `statvfs` | 每次 | 使用率 ≥85% 或剩余 <5 GiB | P1 | 回到阈值内 | 清理临时文件（需批准）/扩容（需批准） | 待所有者指定 |
| `backup_stale` | `last-success.json`/最新备份 | 每次 | 缺失或 > 26 小时 | P1 | 新备份成功 | 手动补备份并排查 timer；未备份前禁止迁移 | 待所有者指定 |
| `backup_invalid` | 标记/文件大小/完整性 | 每次 | 标记无效/空文件/大小不匹配 | P1 | 新备份校验通过 | 重新执行备份并校验 | 待所有者指定 |
| `budget_guard` | `mobile_budget` | 每次 | `guard_state!=ok` / 账本行缺失 / 账本与调用不一致 | P1 | 账本恢复 ok 且一致 | 关闭付费能力，人工核查账本，禁止自动释放 UNKNOWN | 待所有者指定 |
| `budget_unknown_calls` | `mobile_budget_calls` | 每次 | unknown 调用数 ≥1 | P1 | 人工处置后清除（不自动释放） | 核对供应商账单与冻结金额，禁止自动重试/释放 | 待所有者指定 |
| `budget_usage_high` | `mobile_budget` | 每次 | `(spent+reserved+unknown)/limit >= 80%` | P1 | 低于阈值 | 通知所有者，暂停付费调用 | 待所有者指定 |
| `budget_spend_anomaly` | `mobile_budget_calls` settled | 当日 UTC 对比前 7 日中位数 | 当日 > 预算上限或 > 3×中位数且 ≥0.5 CNY | P1 | 次日或恢复 | 核对供应商账单，暂停付费门禁 | 待所有者指定 |
| `monitor_interrupted` | 状态文件 `last_run_ms` | 两次运行间隔 | > 180 s | P1 | 下一次正常运行后自动恢复通知 | 检查 timer/systemd/journald，确认漏采时段 | 待所有者指定 |
| `monitor_state_corrupt` | `state.json` | 每次 | JSON/结构损坏 | P1 | 重置后恢复正常 | 检查磁盘/权限，保留损坏副本排查 | 待所有者指定 |

### 2.3 告警生命周期与发送失败处理

- 同一 key 活跃期间按级别重发间隔去重：P0 15 分钟、P1 60 分钟、P2 240 分钟；条件恢复后发送一次 recovery 通知。
- 发送失败：写入状态文件 pending 队列，按 60 s 起指数退避（上限 900 s）重试，默认最多 5 次；耗尽后记录到 `dead_letters`（脱敏，仅 key/event/severity/attempts/error），后续按重发间隔再尝试。未配置接收端时仅写 journald 并标记 `not_configured`，不视为生产送达。
- 通知 payload 字段固定：`version/event/key/severity/title/message/runbook/value/threshold/timestamp_ms/owner`；不包含环境变量、Token、URL 查询串、数据库行内容或用户素材。
- 接收端配置（`/etc/pocket48-summarizer/ops-monitor.env`，0640 root:pocket48）：`OPS_ALERT_WEBHOOK_URL`、`OPS_ALERT_WEBHOOK_HEADER`、`OPS_ALERT_WEBHOOK_TOKEN`、`OPS_ALERT_OWNER`。Webhook 必须为 HTTPS（隔离演练允许回环 HTTP）。
- 维护静默：计划发布/恢复演练前由运维创建 `/run/pocket48-summarizer/ops-maintenance`，仅抑制 `OPS_MAINTENANCE_SUPPRESS_KEYS` 中的非 P0 告警；发布脚本 drain 时自动产生的 `worker-maintenance` 同理。禁止静默 P0（API 不可用、数据库、预算安全相关告警）。

### 2.4 启用与验证（需所有者授权）

```bash
# 1) 配置 app.env：设置 OPS_METRICS_ENABLED=true 与随机 OPS_METRICS_TOKEN
# 2) 配置 /etc/pocket48-summarizer/ops-monitor.env：OPS_METRICS_TOKEN 同值，
#    填写 OPS_ALERT_WEBHOOK_URL / OPS_ALERT_WEBHOOK_TOKEN / OPS_ALERT_OWNER
# 3) 安装/更新单元（install-server.sh 已安装，生产可手动覆盖后）：
sudo systemctl daemon-reload
sudo systemctl enable --now pocket48-ops-monitor.timer
sudo systemctl list-timers pocket48-ops-monitor.timer
# 4) 手动执行一次并查看脱敏摘要
sudo -u pocket48 /opt/pocket48-summarizer/.venv/bin/pocket48-ops-monitor --print-summary
sudo journalctl -u pocket48-ops-monitor.service -n 50 --no-pager
```

隔离演练命令（不访问生产、不发送真实通知）：

```bash
.venv/bin/python scripts/ops_readiness_drill.py --output /tmp/release-03-drill.json
.venv/bin/python -m pytest -q tests/test_ops_metrics.py tests/test_ops_monitor.py
```

已验证（隔离）：服务不可用/超时触发与去重、Worker 失联/维护抑制/恢复、队列积压、备份过期、预算 UNKNOWN/guard/用量、接收端 500 重试与恢复通知、监控中断与状态损坏、敏感信息不进入 payload/state。
待所有者确认：真实接收渠道、真实告警负责人/值班升级、生产送达验证、阈值标定、`OPS_METRICS_ENABLED` 生产启用。

## 3. 备份、恢复与回滚

### 3.1 备份

- 位置：`/var/backups/pocket48-summarizer/pocket48-<UTC>.sqlite3`，每日 03:30 Asia/Shanghai（`pocket48-summarizer-backup.timer`），保留 14 天。
- `scripts/backup-sqlite.sh`：SQLite `.backup`（包含已提交 WAL 帧）→ 临时文件 `PRAGMA integrity_check` 必须 `ok`、`PRAGMA foreign_key_check` 无违规 → `0600` → 原子改名 → 写 `last-success.json`（`finished_ms/filename/size_bytes/sha256/integrity`）→ 清理过期备份。任一步失败非零退出且不更新成功标记。
- 手动备份与校验：

```bash
sudo -u pocket48 /usr/local/lib/pocket48-summarizer/backup-sqlite.sh
sudo cat /var/backups/pocket48-summarizer/last-success.json
BACKUP=/var/backups/pocket48-summarizer/<filename>
sudo python3 /opt/pocket48-summarizer/scripts/ops_restore.py verify \
  --backup "$BACKUP" \
  --migrations-dir /opt/pocket48-summarizer/src/pocket48_summarizer/migrations --json
```

### 3.2 恢复（禁止直接覆盖运行中的生产库）

触发条件：数据库损坏/完整性失败、迁移失败导致无法启动、回滚目标 release 与当前 schema 不兼容且需回到备份时间点、所有者批准的灾难恢复演练。

决策人：项目所有者 / 指定运维负责人（待所有者指定）。执行前必须取得所有者批准并记录备份时间点、预计 RPO。

命令（获批后在维护窗口执行）：

```bash
# 1) 备份当前配置（不打印密钥）
sudo install -d -m 0700 /var/backups/pocket48-summarizer/env-$(date -u +%Y%m%dT%H%M%SZ)
sudo cp -a /etc/pocket48-summarizer/app.env \
  /etc/pocket48-summarizer/web-blue.env \
  /etc/pocket48-summarizer/web-green.env \
  /var/backups/pocket48-summarizer/env-<ts>/ 2>/dev/null || true
sudo chmod -R 600 /var/backups/pocket48-summarizer/env-<ts>

# 2) 停止所有写入方
sudo systemctl stop pocket48-worker 'pocket48-web@*' pocket48-voice-monitor
sudo systemctl is-active pocket48-worker 'pocket48-web@*' pocket48-voice-monitor || true

# 3) 保留故障现场副本（只读校验）
sudo install -m 600 /var/lib/pocket48-summarizer/pocket48.sqlite3 \
  /var/backups/pocket48-summarizer/pocket48-before-restore-$(date -u +%Y%m%dT%H%M%SZ).sqlite3

# 4) 校验并恢复（脚本会拒绝覆盖运行中的生产库；恢复前二次验证临时副本）
sudo python3 /opt/pocket48-summarizer/scripts/ops_restore.py restore \
  --backup /var/backups/pocket48-summarizer/<filename> \
  --target /var/lib/pocket48-summarizer/pocket48.sqlite3 \
  --migrations-dir /opt/pocket48-summarizer/src/pocket48_summarizer/migrations \
  --replace --confirm-production --json
# 若当前 release 比备份 schema 新，恢复后先完成 app 启动迁移；若备份含目标 release 不存在的迁移会直接拒绝。

# 5) 启动旧/目标 release
sudo systemctl start pocket48-web@<slot> pocket48-worker pocket48-voice-monitor
```

失败处理：校验失败或目标被占用时脚本非零退出且不替换目标；恢复前临时文件自动清理；若替换后服务启动失败，保留现场并立即通知所有者，禁止反复覆盖或自动重试。禁止复制活动的 `-wal`/`-shm` 到目标（脚本在替换后清理目标侧文件）。

恢复后检查：
1. `GET https://api.snh48stats.top/healthz` → 200、`status=ok`、`release` 符合预期、`missing_configuration=[]`；`python3 scripts/check_deployment_config.py` 通过。
2. `ops_restore.py verify` 对恢复后的库/当前备份返回 `integrity=ok`、外键 0、迁移清单与目标 release 兼容。
3. 只读核对 `PRAGMA integrity_check`、`schema_migrations`、关键任务表（`jobs`/`mobile_jobs` 状态、未决任务保留）。
4. 预算账本：`mobile_budget` 与 `mobile_budget_calls` 一致，`unknown_micros` 未被清零；Worker 重启后 `recover_after_restart` 仅将 `calling` 转 `unknown`，不重复扣费/不自动释放；`mobile_g4b_authorization` 状态未被重置。
5. 单 Worker：确认只有一个 `pocket48-worker.service` 实例，`MAINTENANCE_DIR/mobile-worker-instance.lock` 互斥有效。
6. 日志无密钥/签名 URL 泄露；监控无 P0/P1 告警；记录恢复耗时、RPO（备份时间点到故障时间的数据缺失范围）。

### 3.3 蓝绿回滚（获批后执行）

触发：新 release 健康检查失败、5xx/延迟异常、迁移/功能回归、Worker 切换失败。决策人：项目所有者/指定发布决策人（待指定）。

```bash
# 只读记录现场（不输出 env 密钥）
sudo cat /var/lib/pocket48-summarizer/deploy/active-slot /var/lib/pocket48-summarizer/deploy/previous-slot
readlink -f /opt/pocket48-summarizer-slots/blue /opt/pocket48-summarizer-slots/green \
  /opt/pocket48-summarizer-worker /opt/pocket48-summarizer-voice-monitor
curl -fsS https://api.snh48stats.top/healthz

# 切回上一槽位（脚本内使用统一域名健康检查，失败自动回切或保持原槽）
sudo /opt/pocket48-summarizer/scripts/rollback-release.sh
```

停止条件：目标槽健康检查失败、公网健康检查失败、Caddy 校验失败、Worker 排空超时（`WORKER_DRAIN_SECONDS`，默认 600s）或数据库迁移不兼容。遇到停止条件时脚本清理并保持/回切原槽；记录原因并通知所有者，不继续自动重试。

回滚后检查：`/healthz` 返回目标 release、公网与槽位健康检查通过、Worker/voice-monitor 指向同一 release、未决任务保留、预算账本一致且 `unknown` 未释放、监控无 P0/P1、日志脱敏；记录事件时间线与影响。

### 3.4 隔离演练记录（可重复执行）

```bash
.venv/bin/python scripts/ops_readiness_drill.py --output /tmp/release-03-drill.json
.venv/bin/python -m pytest -q tests/test_backup_restore.py tests/test_rollback_ops.py
```

演练覆盖：最新迁移（001–045）临时 SQLite、WAL 未 checkpoint 的已提交数据包含、备份一致性与恢复完整性、损坏备份拒绝、迁移不兼容拒绝、恢复失败不破坏目标、生产库覆盖保护（需 `--confirm-production` 且服务全部停止）、任务状态保留、预算账本一致、`calling` 重启冻结且幂等不重复扣费、单 Worker 文件锁、蓝绿健康检查失败保持旧槽并切回、恢复后旧 release 启动 `/healthz` 200。实测耗时以 `ops_readiness_drill.py` 输出的 `backup_duration_ms`/`verify_duration_ms`/`restore_duration_ms` 为准（隔离环境，不代表生产磁盘/数据量）。

未验证（需要另行授权）：生产真实备份存在性/恢复、生产蓝绿 `rollback-release.sh` 执行与 Caddy/systemd 实切、生产 OSS 恢复、Android 商店版本回退（#116 签名尚未完成）。
