# Pocket48 Backend 运维与发布运行手册（RELEASE-03 / REVIEW-FIX-01）

本手册覆盖生产域名、当前腾讯云 Mobile API + Nginx 架构的监控告警、恢复安全与回滚，同时保留历史 Caddy 蓝绿部署（legacy profile）兼容说明。**当前正式生产以 `deploy/production-mobile/README.md` 的 Mobile API 架构为准**；旧的 `deploy/Caddyfile`、`deploy/systemd/pocket48-web@.service`、`scripts/install-server.sh` 仅用于兼容/历史环境，不得对当前生产执行迁移或重装。

所有阈值、负责人和接收渠道中标注为“建议默认值 / 待所有者确认”的项目必须在正式发布前由所有者确认；本仓库不含任何生产密钥、真实通知地址或个人信息；生产操作需另行授权。

## 0. 两套部署配置

| 维度 | 当前生产（profile=mobile） | 历史兼容（profile=legacy） |
| --- | --- | --- |
| 反向代理 | 现有 Nginx（`/etc/nginx/conf.d/pocket48-api.conf`，证书 `/etc/nginx/ssl/pocket48-api/`） | Caddy（`deploy/Caddyfile`） |
| 服务 | `pocket48-mobile-api.service`（127.0.0.1:18082，`worker_enabled=false`）+ 独立 `pocket48-mobile-worker.service` | `pocket48-web@blue/green` + `pocket48-worker` + voice-monitor |
| Release | `/opt/pocket48-mobile/releases/<sha>`（systemd drop-in/WorkingDirectory 解析） | `/opt/pocket48-summarizer-slots/{blue,green}` |
| 配置/数据/备份/运行 | `/etc/pocket48-mobile/app.env`；`/var/lib/pocket48-mobile`；`/var/backups/pocket48-mobile`；`/run/pocket48-mobile` | `/etc/pocket48-summarizer/app.env`、`/var/lib/pocket48-summarizer` 等 |
| 实际数据库 | 由 `app.env DATA_DIR + DATABASE_NAME` 解析，**不猜测文件名** | `pocket48.sqlite3` |
| 运维模板 | `deploy/production-mobile/` | `deploy/ops-monitor.env.example`、旧 unit |

当前付费基线：`MOBILE_ANALYSIS_ENABLED=false`、`MOBILE_HIGHLIGHTS_ENABLED=false`、`MOBILE_HIGHLIGHT_REANALYSIS_ENABLED=false`、`MOBILE_UPLOAD_ONLY_ENABLED=true`、`MOBILE_SINGLE_JOB_GATE_ENABLED=true`。`mobile_prod_preflight.py` 会检测并拒绝付费门禁被意外打开。

## 1. 统一生产域名（Issue #159）

- 唯一来源：`deploy/domain.env`（`PUBLIC_DOMAIN=api.snh48stats.top`、`PUBLIC_BASE_URL=https://api.snh48stats.top`）。
- 一致性消费方：`deploy/Caddyfile`（legacy）、`deploy/app.env.example`、`scripts/deploy-common.sh`、`scripts/github-actions-deploy-command.sh`、`.github/workflows/deploy-production.yml`（`vars.PRODUCTION_URL` 默认 canonical，HTTPS 校验）、`deploy/README.md`、`scripts/check_deployment_config.py`（CI/发布门禁）。
- 当前 Nginx 生产使用既有 `api.snh48stats.top` 配置与证书；**不自动修改 Nginx/DNS/证书**。`deploy/production-mobile/ops-monitor-mobile.env.example` 的 `OPS_NGINX_API_CONF`、`OPS_TLS_HOSTNAME` 需与生产一致。
- 旧域名 `p48.ruokezhang.com` 仅保留在历史审计/证据和产品水印；现行部署/健康检查/监控/回滚不再使用。
- 可重复检查：

```bash
python3 scripts/check_deployment_config.py
curl -fsS --proto '=https' --tlsv1.2 https://api.snh48stats.top/healthz
# 期望：status=ok、release 与当前运行 Release 一致、missing_configuration=[]
```

## 2. 只读预检与部署后检查（当前 Mobile 架构）

生产虚拟环境在 Release 目录内：`R=/opt/pocket48-mobile/releases/<sha>`（`$R/.venv/bin/python`），不存在 `/opt/pocket48-mobile/.venv` 时不要假设该路径。下文统一使用 `R` 变量。

```bash
R=/opt/pocket48-mobile/releases/<sha>
# 生产只读预检（不写文件、不打印 app.env 密钥）
sudo -u pocket48 "$R/.venv/bin/python" "$R/scripts/mobile_prod_preflight.py" --json
# 部署后严格检查（要求 health/release/API+Worker/心跳全部符合）
sudo -u pocket48 "$R/.venv/bin/python" "$R/scripts/check_mobile_deploy.py" \
  --expected-release <SHA> --venv-dir "$R/.venv" --json
```

未显式给出 `--venv-dir` 时，预检按 API unit 的 `ExecStart` → `<release>/.venv` → `/opt/pocket48-mobile/.venv` 顺序解析真实虚拟环境。

预检内容：`app.env` 可读且派生真实数据库路径；SQLite `quick_check`/迁移数；付费门禁基线；使用 systemd `show` 解析 API/Worker 状态与当前 Release（`WorkingDirectory`/`ExecStart`，不猜测）；API 超时/TLS/`missing_configuration`/`worker_enabled=false`/release 一致性；独立 Worker 心跳/ready；Nginx 配置/证书有效期；备份标记与时效；恢复安全门禁；外部 watchdog 配置状态（未配置标记 `not_configured_pending_authorization`）。
退出码：0 无失败（warnings 可见，`--strict` 时 warnings 也非零）；1 存在失败/错误；隔离语料输出为脱敏 JSON。

## 3. 监控与告警（Issue #160）

### 3.1 采集方式

- Mobile 专用单元：`deploy/production-mobile/systemd/pocket48-ops-monitor-mobile.{service.template,timer}` + `deploy/production-mobile/ops-monitor-mobile.env.example`；独立 dead-man 单元 `pocket48-ops-deadman-mobile.{service.template,timer}`；备份单元 `pocket48-mobile-backup.{service.template,timer}`。
- 监控可执行文件来自当前 Release（安装脚本按 systemd 解析到的 Release 渲染 `ExecStart`），加载 `/etc/pocket48-mobile/app.env` + `/etc/pocket48-mobile/ops-monitor.env`；`OPS_DEPLOY_PROFILE=mobile`。
- `pocket48-ops-monitor.timer` 每分钟一次；独立 `pocket48-ops-deadman.timer` 每 2 分钟检查主监控状态，避免主 timer 停摆漏报；整机失联只能依赖外部 watchdog（模板 `OPS_EXTERNAL_WATCHDOG_PING_URL` 为空时标记 `not_configured_pending_authorization`，不得宣称完整覆盖）。
- 指标 `/metrics` 默认关闭，需 `OPS_METRICS_ENABLED=true` + 非空 `OPS_METRICS_TOKEN`（app.env 与 ops-monitor.env 同值；Token 不进日志/告警 payload）。
- 采集只读：SQLite `mode=ro` + `query_only=ON` 单快照；不修改业务数据库；状态文件仅写 `OPS_STATE_DIR`；不记录路径/查询串/Token/签名 URL/音频/转写/用户素材。

### 3.2 信号、窗口、阈值、级别与恢复（默认值待所有者确认）

| 告警 key | 采集位置 | 窗口/持续 | 默认阈值 | 级别 | 恢复条件 |
| --- | --- | --- | --- | --- | --- |
| `api_unavailable` | `/healthz` | 每次 1 分钟 | 非 200/`status!=ok`/`missing_configuration` 非空/超时/TLS 错/非法 JSON | P0 | 恢复正常 |
| `api_service_unhealthy` | systemd API unit | 每次 | 状态非 active（含 not_found/query_failed/unavailable/timeout/permission_denied） | P1 | active |
| `api_worker_role_mismatch` | `/healthz.worker_enabled` | 每次 | 与 `OPS_EXPECT_API_WORKER_ENABLED=false` 不一致 | P1 | 一致 |
| `api_version_mismatch` | `/healthz.release` vs 当前 Release | 每次 | release 不一致 | P1 | 一致 |
| `api_latency_high` / `api_p95_latency_high` | health 探测耗时 / `/metrics` 延迟桶 | 每次 / 300s 且 ≥20 请求 | >2000ms | P1 | 低于阈值 |
| `api_5xx_rate_high` | `/metrics` | 300s 窗口 ≥20 请求 | 5xx 比例 >5% | P0 | 低于阈值 |
| `api_4xx_rate_high` | `/metrics` | 300s 窗口 ≥20 请求 | 4xx 比例 >25% | P2 | 低于阈值 |
| `api_metrics_unavailable` | `/metrics` | 每次 | 404/鉴权/超时/结构非法 | P1 | 恢复正常 |
| `worker_unhealthy` / `worker_heartbeat_stale` | systemd Worker + ready/heartbeat + 维护标记 | 每次 | 非 active（无维护）/状态未知/心跳年龄 >120s | P1 | 恢复 active+新鲜心跳 |
| `queue_backlog` | SQLite jobs/mobile_jobs | 每次 | 排队 >20 或最久等待 >900s | P1 | 恢复 |
| `database_unhealthy` / `database_wal_large` | SQLite `quick_check`/只读打开/WAL | 每次 | 失败 / WAL >256MiB | P0 / P2 | 恢复 |
| `disk_space_low` | `statvfs` | 每次 | 使用率 ≥85% 或剩余 <5GiB | P1 | 恢复 |
| `backup_stale` / `backup_invalid` | `last-success.json` + 文件 SHA-256 | 每次；哈希默认每 24h 或文件/标记变化时重算 | 缺失或 >26h / 标记无效/空文件/大小或 SHA-256 不匹配 | P1 | 新备份标记与哈希校验通过 |
| `budget_guard` / `budget_unknown_calls` / `budget_usage_high` / `budget_spend_anomaly` | `mobile_budget`/`mobile_budget_calls` 只读 | 每次；日费用按 UTC 日对比前 7 日中位数 | guard!=ok/不一致；unknown≥1；使用率≥80%；当日>上限或>3×中位数且≥0.5CNY | P1 | 人工对账/恢复（不自动释放 UNKNOWN） |
| `memory_pressure_low` | `/proc/meminfo` `MemAvailable` | 连续 3 次（可配置） | <300MiB | P1 | 高于阈值 |
| `oom_kill_detected` | `/proc/vmstat` `oom_kill` 增量 | 每次 | 增量 >0 | P1 | 下一次运行（事件型） |
| `api_memory_high` / `worker_memory_high` | systemd MainPID + `/proc/<pid>/status` VmRSS | 每次 | API >512MiB / Worker >1GiB（默认待确认） | P1 | 低于阈值 |
| `tls_cert_expiry_30` / `_14` / `_7` | 实际公网 TLS（默认系统 CA 校验+sni）或 `OPS_TLS_CERT_PATH` | 每次 | 剩余 ≤30 天 P2、≤14 天 P1、≤7 天 P0 | P2/P1/P0 | 续期后 >30 天 |
| `tls_cert_invalid` | 同上 | 每次 | 证书校验/域名/读取失败或已过期 | P1 | 恢复正常 |
| `monitor_interrupted` / `monitor_state_corrupt` | 状态文件 `last_run_ms`/JSON | 每次 | 间隔 >180s / 状态损坏 | P1 | 恢复 |
| `monitor_stopped` | 独立 dead-man timer | 每 2 分钟 | 主监控状态 >300s 未更新 | P1 | 主监控恢复 |
| `restore_safety_gate_active` | `<data_dir>/restore-safety-gate.json` | 每次 | 门禁存在 | P1 | 人工外部对账后清除 |
| `worker_unhealthy` 维护抑制 | `worker-maintenance`/`ops-maintenance` | 每次 | 抑制 worker/queue 非 P0 告警，不误发恢复 | — | 维护标记移除 |

### 3.3 告警去重/恢复/重试/脱敏

- 同一 key 活跃期间按级别重发间隔去重：P0 15 分钟、P1 60 分钟、P2 240 分钟；条件恢复发送一次 recovery。
- 主监控与独立 dead-man 共用有序 Outbox（`src/pocket48_summarizer/alert_outbox.py`）：每个事件持久化唯一 `event_id` 与同一告警 key 内单调 `sequence`；同一 key 仅发送最早未处理事件，**FIRING 未送达前 RECOVERY 不会越序发送**，不同告警 key 相互独立；状态明确区分 `pending`/`sending`/`retry_wait`/`delivered`/`dead_letter`。
- 接收端发送失败进入重试队列：主监控默认 60s 起指数退避（上限 900s、最多 5 次）；dead-man 默认 60s 起指数退避（上限 900s、最多 3 次，`OPS_DEADMAN_RETRY_MAX_SECONDS`/`OPS_DEADMAN_MAX_ATTEMPTS` 可调）。发送前先持久化 `sending` 状态，进程被终止或服务重启后归并为 `retry_wait` 并继续恢复投递；状态写入失败时不发送网络请求。
- 耗尽最大尝试后事件进入**可恢复** Dead Letter（保留完整脱敏 payload、`event_id`、`sequence`、`attempts`、`last_error` 与时间信息，状态 `dead_letter`，不再伪装成已送达）；**不截断、不静默删除**未送达死信（主监控与 Deadman 统一策略）。默认冷却 3600 秒后自动重新入队重试（`OPS_ALERT_DEAD_LETTER_RETRY_SECONDS` / `OPS_DEADMAN_DEAD_LETTER_RETRY_SECONDS`），仍受指数退避、最大尝试和每 key 顺序保护；接收端恢复后也可由所有者授权执行人工安全重投：
  ```bash
  sudo -u pocket48 /opt/pocket48-mobile/releases/<sha>/.venv/bin/pocket48-ops-monitor --requeue-dead-letters
  sudo -u pocket48 /opt/pocket48-mobile/releases/<sha>/.venv/bin/python \
    /opt/pocket48-mobile/releases/<sha>/scripts/ops_deadman.py --requeue-dead-letters
  ```
  人工重投仅跳过死信等待冷却，仍遵守事件顺序、唯一性、最大尝试与脱敏；已送达事件不会因重复执行而再次发送。
- 跨进程互斥：主监控状态 `state.json` 与 Deadman 状态 `deadman-state.json` 各自使用同目录锁文件 `<state_file>.lock`（`0600`，定期服务与手动 `--requeue-dead-letters` 共用同一 `fcntl.flock` 排他锁）；覆盖读取、修改、发送、死信处理与最终持久化，进程异常退出后由内核自动释放。root 手工操作时锁文件属主自动对齐到状态文件/状态目录属主，避免阻塞 `pocket48` 服务账户。
- **投递语义为 At-least-once，不是 Exactly-once**：不假设飞书自定义机器人提供商端幂等能力。飞书已返回成功但本地尚未持久化 `delivered` 时若进程崩溃，重启后会再次发送同一事件；消息正文包含 `事件ID：<event_id>` 用于人工识别重复通知。事件不会因崩溃丢失。
- 未配置 webhook 仅写 journald 并标 `not_configured`，保留 pending 等待配置完成，**不视为生产送达**。
- 告警状态文件（`state.json` / `deadman-state.json`）向后兼容旧版字段，加载时自动补齐 `outbox_version=2`、`event_id`、`sequence`、`status`；旧死信记录保留为历史归档。该修复**不修改 SQLite Schema，无需数据库 Migration**。
- payload 仅固定字段（key/severity/title/message/runbook/value/threshold/timestamp/owner）；消息/状态/日志经 `logsafe.scrub` 脱敏。
- 接收端配置（`/etc/pocket48-mobile/ops-monitor.env` 0640 root:pocket48）：`OPS_ALERT_WEBHOOK_URL`（HTTPS，隔离回环 HTTP 仅演练）、`OPS_ALERT_WEBHOOK_HEADER`、`OPS_ALERT_WEBHOOK_TOKEN`、`OPS_ALERT_OWNER`（默认占位 `unassigned (待所有者确认)`）。
- 飞书自定义机器人传输：主监控与独立 dead-man 共用适配模块，把内部告警转换为带 `Pocket48` 标识的 `msg_type=text` 消息（含环境/级别/FIRING 或 RECOVERY/标题/详情/时间/负责人）；仅 HTTP 2xx 且响应 JSON `code=0` 视为送达，否则进入重试/Dead Letter。Webhook URL 仅通过 URL 鉴权，`OPS_ALERT_WEBHOOK_TOKEN` 留空时不附加 Authorization Header；错误日志与消息不输出完整 Webhook 或凭据。
- 维护静默：发布/恢复前创建 `/run/pocket48-mobile/ops-maintenance`（deploy/恢复脚本也会创建 `worker-maintenance`）；仅抑制非 P0，P0 永不静默。
- **待所有者确认（仍阻塞发布）**：真实负责人/值班升级、真实接收渠道、生产送达验证、阈值标定、`OPS_METRICS_ENABLED` 生产启用、外部 watchdog 渠道。

### 3.4 启用（所有者授权后）

安装、启用、验证必须按顺序执行；首次执行三个单元都走 systemd service，确保加载 `EnvironmentFile` 与沙箱限制，而不是直接调用二进制。

```bash
R=/opt/pocket48-mobile/releases/<sha>
# 1) Dry-run 核对计划（目标路径、操作类型、预期 UID/GID/mode、Timer 操作）
sudo "$R/.venv/bin/python" "$R/scripts/install_mobile_ops.py" \
  --release-dir "$R" --dry-run --json
# 2) 正式安装（默认不启用 Timer；错误权限会自检失败并回滚）
sudo "$R/.venv/bin/python" "$R/scripts/install_mobile_ops.py" --release-dir "$R" --json
# 3) 首次执行（使用 systemd service 以加载 EnvironmentFile）
sudo systemctl start pocket48-mobile-backup.service
sudo systemctl start pocket48-ops-monitor-mobile.service
sudo systemctl start pocket48-ops-deadman-mobile.service
# 4) 启用定时器（安装器/系统均按实际状态执行，不会重复启动）
sudo systemctl daemon-reload
sudo systemctl enable --now pocket48-ops-monitor-mobile.timer \
  pocket48-ops-deadman-mobile.timer pocket48-mobile-backup.timer
sudo systemctl list-timers 'pocket48-*'
sudo systemctl status pocket48-mobile-backup.service --no-pager
```

`OPS_METRICS_TOKEN` / `OPS_ALERT_WEBHOOK_TOKEN` 的安全配置方式（**不要把真实 Token 写入仓库、聊天记录或日志**）：

```bash
# 生成随机 token 并只写入 0640 root:pocket48 的配置文件；命令不回显 token
umask 077
TOKEN_FILE=$(mktemp)
openssl rand -hex 32 > "$TOKEN_FILE"   # 或 head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n'
sudo install -m 0640 -o root -g pocket48 "$TOKEN_FILE" /etc/pocket48-mobile/ops-monitor.token
# 使用编辑器在 /etc/pocket48-mobile/app.env 与 ops-monitor.env 中填入同值
# OPS_METRICS_ENABLED=true / OPS_METRICS_TOKEN=<同上值>，随后删除临时文件
rm -f "$TOKEN_FILE"
```

运维状态目录 `/var/lib/pocket48-mobile/ops-monitor` 由安装器在安装时创建为 `pocket48:pocket48 0750`；已存在时安装器只校验不递归改权限。监控状态文件由 monitor/deadman 首次运行时写入。

## 4. 备份、恢复与差异审计

### 4.1 备份

- Mobile 位置：`/var/backups/pocket48-mobile/pocket48-<UTC>.sqlite3` + `last-success.json`（`finished_ms/filename/size_bytes/sha256/integrity`）；每日 03:30 Asia/Shanghai；保留 14 天；单元见 `deploy/production-mobile/systemd/pocket48-mobile-backup.*`。
- `scripts/backup-sqlite.sh`（调用 `scripts/backup_sqlite.py`）：SQLite 在线 `.backup`（含已提交 WAL）→ 临时文件 `integrity_check`/`foreign_key_check` → SHA-256 → `0600` → 原子替换 → 原子写成功标记 → 过期清理；失败非零退出且不更新成功标记。获取共享操作锁，与恢复/部署独占锁互斥；`POCKET48_DEPLOY_PROFILE=mobile` 且 `DATA_DIR`/`DATABASE_NAME` 缺失时 fail closed，不猜测库名。
- 手动备份/校验：

```bash
# 首次/手动备份：优先走 systemd service，确保加载 EnvironmentFile 与沙箱
sudo systemctl start pocket48-mobile-backup.service
sudo systemctl status pocket48-mobile-backup.service --no-pager
# 等价的手动执行（需要先显式导出 DATA_DIR/DATABASE_NAME/POCKET48_BACKUP_DIR）
sudo -u pocket48 env POCKET48_DEPLOY_PROFILE=mobile POCKET48_BACKUP_DIR=/var/backups/pocket48-mobile \
  DATA_DIR=/var/lib/pocket48-mobile DATABASE_NAME=<实际数据库文件名> \
  /usr/local/lib/pocket48-mobile/backup-sqlite.sh
BACKUP=/var/backups/pocket48-mobile/<filename>
R=/opt/pocket48-mobile/releases/<sha>
sudo "$R/.venv/bin/python" "$R/scripts/ops_restore.py" verify \
  --backup "$BACKUP" \
  --migrations-dir "$R/src/pocket48_summarizer/migrations" --json
```

### 4.2 恢复（禁止覆盖运行中的生产库）

触发条件：数据库损坏/完整性失败、迁移失败无法启动、回滚目标 schema 不兼容且需回到备份点、所有者批准演练。决策人：项目所有者/指定运维负责人（**待所有者指定**）。

**恢复前安全模型（P1-02/03/04）：**

1. 目标分类：受保护生产路径（内置 `/var/lib/pocket48-mobile`、`/var/lib/pocket48-summarizer`、部署配置解析出的实际 DB、符号链接/硬链接别名、附加 `--protected-path`）→ `production`；显式 `--isolate` 且不命中任何保护路径 → `isolated`；其余 → `unknown` 拒绝覆盖。`--isolate` 不能覆盖生产路径；自定义 `--production-db` 只是**追加**保护，不能替换内置保护。
2. 生产恢复必须 `--confirm-production`；`/proc` 进程占用扫描中 ENOENT/ESRCH（确认进程已退出）可忽略，EACCES/EPERM/I/O 等无法确认的读取错误一律按 `proc_unverifiable` 拒绝恢复；对全部写入方单元（mobile API/Worker/backup service/timer，或 legacy 对应单元）逐个确认 `LoadState=loaded + ActiveState=inactive + SubState=dead + MainPID=0`；active/activating/deactivating/reloading/failed/not-found/query_failed/timeout/permission_denied/systemd 不可用一律拒绝；并扫描 `/proc/*/fd` 检查是否仍有进程持有目标 DB/WAL/SHM。
3. 获取独占维护锁 `<runtime>/ops-operation.lock`（与备份共享锁、部署/恢复互斥）；创建维护标记 `ops-restore-maintenance`/`worker-maintenance`；中断 journal `ops-restore-in-progress.json`（上次中断/失败需 `--acknowledge-interrupted` 才能继续）。
4. 保留现场：`/var/backups/pocket48-mobile/pre-restore-<UTC>-<id>/`（0700）保存当前库一致性快照（或损坏库原始文件 + `-wal`/`-shm`）、`restore-audit.json`、`restore-result.json`，并校验快照/原始文件哈希。
5. 差异审计：对比当前库与备份的 `mobile_budget`、`mobile_budget_calls`（新增 settled/calling/unknown、金额变化）、`mobile_g4b_authorization`（可用/已消耗转换）、`mobile_jobs`/`mobile_stages`（云端任务/remote_id 新增或变化）、`mobile_summary_nodes`/`mobile_highlight_calls`/`mobile_results`、`mobile_reconciliations`、`mobile_uploads`（新增/删除状态/对象引用变化）以及 `jobs`/`video_clips`/`video_clip_exports`/`ai_cover_assets`/`room_voice_processing_jobs` OSS 引用。报告只含计数与状态转换，不含 key、对象/请求 ID 或用户内容；始终声明供应商账单/OSS 对象存在性/在途调用未在本地核验。
6. 默认阻止：存在外部副作用差异或当前库不可读（UNKNOWN）时普通生产恢复被拒绝；灾难恢复必须显式 `--disaster-recovery --authorization-reference <审批号> --recovery-plan <说明>`，并保留 `restore-audit.json`。当前库损坏时不得视为无差异，保留损坏主库/WAL/SHM 并标记 UNKNOWN。
   **外部状态未核实**：`restore-audit.json` 始终记录 `external_unverified`（供应商账单、OSS 对象、远端进行中任务）、`external_reconciliation_required=true`、`fully_verified=false`；在这些外部状态尚未核实完成时，生产恢复**必须保留持久安全门禁**（`reason=external_reconciliation_pending`），付费能力保持关闭。只有显式提供 `--confirm-external-reconciliation --external-reconciliation-reference <对账证据号>`（且本地无差异、无灾难恢复/切换失败）时，才不因外部未核实而保留新门禁；本地无差异不等于外部状态已核实。
7. 恢复前在目标旁建立**持久安全门禁** `<data_dir>/restore-safety-gate.json`（独立于 DB，恢复历史库不能回退它）：破坏性恢复期间始终存在，成功且无需持久化时仅移除本次临时门禁；外部状态未核实/灾难恢复/外部差异/切换后失败时永久保留，直至人工完成外部对账后**显式删除**。门禁生效时应用 `create_mobile_service` 强制关闭付费分析/高光/重分析（adapter=None），`/analysis-jobs` 等返回 `503 restore_safety_gate`，Worker 不 claim/不清理/不调用供应商，重启不会自动解除门禁。
8. 暂存副本：复制备份 → 二次完整性/迁移兼容校验 → 将 `calling` 预算调用冻结为 `unknown`（无新供应商调用、UNKNOWN 不释放，多次恢复幂等）→ 设置 UID/GID 与权限（保留原库所有者/组与 `0600/0640`，不使用 777；校验服务账户对父目录执行与目标读写权限）。
9. WAL/SHM 处置：把旧 `-wal`/`-shm` 复制到现场目录后移出目标目录；原子替换主库并 fsync 目录；切换后再次校验完整性、写入方状态、服务账户访问权限；失败结果明确区分 `pre_switch_failed`（原库未改）、`switched_post_validation_failed`（已切换但校验失败，保留服务停止/维护标记/安全门禁）与 `unknown`。

命令（获批后、维护窗口，以 mobile 为例）：

```bash
# 0) 只读预检与备份校验
R=/opt/pocket48-mobile/releases/<sha>
sudo "$R/.venv/bin/python" "$R/scripts/mobile_prod_preflight.py" --json
BACKUP=/var/backups/pocket48-mobile/<filename>
MIGRATIONS="$R/src/pocket48_summarizer/migrations"
sudo "$R/.venv/bin/python" "$R/scripts/ops_restore.py" verify \
  --backup "$BACKUP" --migrations-dir "$MIGRATIONS" --json

# 1) 备份配置（目录 0700、文件 0600；不打印密钥）
sudo install -d -m 0700 /var/backups/pocket48-mobile/env-<ts>
sudo cp -a /etc/pocket48-mobile/app.env /etc/pocket48-mobile/ops-monitor.env \
  /var/backups/pocket48-mobile/env-<ts>/ 2>/dev/null || true
sudo chmod 700 /var/backups/pocket48-mobile/env-<ts>
sudo find /var/backups/pocket48-mobile/env-<ts> -type f -exec chmod 600 {} +

# 2) 停止所有写入方（生产保护要求全部确认停止）
sudo systemctl stop pocket48-mobile-worker.service pocket48-mobile-api.service \
  pocket48-mobile-backup.timer pocket48-mobile-backup.service

# 3) 普通恢复（无外部差异且当前库可读）
sudo "$R/.venv/bin/python" "$R/scripts/ops_restore.py" restore \
  --profile mobile --backup "$BACKUP" \
  --target /var/lib/pocket48-mobile/<实际数据库文件名> \
  --migrations-dir "$MIGRATIONS" --replace --confirm-production --json

# 4) 存在外部差异/当前库损坏时的灾难恢复（需独立授权）
sudo "$R/.venv/bin/python" "$R/scripts/ops_restore.py" restore \
  --profile mobile --backup "$BACKUP" \
  --target /var/lib/pocket48-mobile/<实际数据库文件名> \
  --migrations-dir "$MIGRATIONS" --replace --confirm-production \
  --disaster-recovery --authorization-reference "<审批号>" \
  --recovery-plan "<恢复计划与外部对账安排>" --json

# 5) 启动并验证
sudo systemctl start pocket48-mobile-api.service pocket48-mobile-worker.service
sudo "$R/.venv/bin/python" "$R/scripts/check_mobile_deploy.py" \
  --expected-release <sha> --venv-dir "$R/.venv" --json
```

停止条件：目标分类不确定/生产未确认、任一写入方非确认停止或 systemd 状态未知、进程仍持有 DB、迁移不兼容、备份/副本完整性或预算账本不一致、权限/所有者设置失败、WAL 处置失败、切换失败、恢复冲突锁、guard 门禁无法写入。失败处理：按阶段输出非零退出；切换前失败不修改原库并清理临时文件；切换后失败保留维护标记/门禁、服务保持停止，不声称原库未修改，不自动覆盖更早备份，通知所有者并人工处理。`--isolate` 仅用于隔离演练/临时库，不得对生产使用。

恢复后检查：
1. `check_mobile_deploy.py`/`/healthz` 200、`status=ok`、release 与目标一致、`missing_configuration=[]`、`worker_enabled=false`。
2. 恢复后 `verify_backup` 完整性/外键/迁移兼容；`mobile_budget` 与 `mobile_budget_calls` 一致、UNKNOWN 未释放、`calling` 已冻结、`mobile_g4b_authorization` 未被未经核验重置或消耗。
3. 若存在 `restore-safety-gate.json`：监控应出现 `restore_safety_gate_active`；人工完成供应商账单、OSS 对象、一次性授权、未决任务对账并留存证据后，经所有者批准**显式删除门禁文件**，再重启/验证 API 能力与 Worker。
4. 单 Worker 锁（`MAINTENANCE_DIR/mobile-worker-instance.lock`）有效；日志无密钥/签名 URL；监控无 P0/P1；记录恢复耗时、备份时间点与 RPO。

## 5. 应用 Release 回滚（与数据库恢复分离）

优先只回滚应用，保留当前数据库、预算账本、一次性授权、恢复安全门禁和 `app.env`：

```bash
R=/opt/pocket48-mobile/releases/<current-sha>
sudo "$R/.venv/bin/python" "$R/scripts/rollback_mobile_release.py" \
  --target-release /opt/pocket48-mobile/releases/<previous-compatible-sha> \
  --health-url https://api.snh48stats.top/healthz --confirm --json
```

- 触发条件：新 Release 健康检查失败、5xx/延迟异常、功能回归、Worker 切换失败；决策人：项目所有者/指定发布决策人（**待所有者指定**）。
- 前置：API/Worker active；当前 Release 可由 systemd 解析；目标 Release 目录存在；**当前库 `schema_migrations` 必须全部为目标 Release 已知迁移**，否则拒绝并转入独立数据库灾难恢复流程。目标库/门禁哈希在前后核对不变。
- 动作：备份 API/Worker 现有 drop-in（含 `zz-pocket48-release-path.conf`），写入仅指向目标 Release 的 drop-in（`WorkingDirectory` + 重置 `ExecStart` 为替换前缀后的原 argv），`daemon-reload` + 重启 API/Worker，核验 health release/`missing_configuration`/`worker_enabled` 与 DB/门禁不变。
- 失败：恢复备份 drop-in、`daemon-reload` 并重启原服务；报告 `failed_rollback_restored` 或 `failed_rollback_unknown`；数据库仍不修改。停止条件：服务非 active、目标 Release/exec 缺失、schema 不兼容、健康检查失败。
- 历史 Caddy 蓝绿回滚（legacy）仍为 `scripts/rollback-release.sh`（`deploy-common.sh` 统一域名健康检查），按 legacy 环境使用。

数据库灾难恢复仍按 §4 独立审批执行；不得用历史数据库恢复替代应用回滚，也不得用应用回滚掩盖 schema 不兼容。

## 6. 运维配置撤销/回退与增量安装

```bash
R=/opt/pocket48-mobile/releases/<sha>
# 增量安装/升级（保留现有配置，仅写 pocket48-ops-*/pocket48-mobile-backup*/备份脚本副本/缺失的 ops env）
sudo "$R/.venv/bin/python" "$R/scripts/install_mobile_ops.py" --release-dir "$R" --dry-run --json
sudo "$R/.venv/bin/python" "$R/scripts/install_mobile_ops.py" --release-dir "$R" --json
# 仅启用 Timer（文件未变化时也会按实际 Timer 状态执行）
sudo "$R/.venv/bin/python" "$R/scripts/install_mobile_ops.py" --release-dir "$R" --enable --json
# 回退某次安装（恢复被修改文件的内容/UID/GID/mode、删除新建文件与空目录、恢复 Timer 原始状态）
sudo "$R/.venv/bin/python" "$R/scripts/install_mobile_ops.py" \
  --rollback /var/backups/pocket48-ops-installer/ops-install-<ts>
# 卸载运维单元与备份脚本副本（保留 ops-monitor.env 与监控状态供审计）
sudo "$R/.venv/bin/python" "$R/scripts/install_mobile_ops.py" --uninstall
```

安装脚本默认从 API unit `ExecStart` → `<release>/.venv` → `/opt/pocket48-mobile/.venv` 解析生产虚拟环境（需存在 `bin/pocket48-ops-monitor`、`bin/python`），也可用 `--venv-dir` 指定；校验目标 Release SHA 与 `scripts/ops_deadman.py`。所有权/权限按用途固定：systemd 单元与 `/usr/local/lib/pocket48-mobile/*` 为 `root:root`，`ops-monitor.env` 为 `root:pocket48 0640`，状态目录与日常 SQLite 备份目录 `/var/backups/pocket48-mobile` 为 `pocket48:pocket48 0750`，安装事务备份根 `/var/backups/pocket48-ops-installer` 为 `root:root 0700`。幂等重复执行返回 `unchanged` 且不新建备份目录；失败/启用 timer 失败自动回滚本次文件内容、所有权、权限、新建目录与 Timer 状态；回滚不完整时输出 `rollback_failed` 与人工恢复信息。不修改 Nginx、不修改其他 systemd 服务、不打印密钥、不回滚业务数据库。默认不启用 timer，需所有者确认 webhook/owner/metrics token 后启用。

## 7. 可重复验证与隔离演练

```bash
python3 scripts/check_deployment_config.py
bash -n scripts/*.sh
.venv/bin/python -m compileall -q src scripts
.venv/bin/python -m pytest -q
.venv/bin/python scripts/ops_readiness_drill.py --output /tmp/release-03-drill.json
```

隔离演练覆盖：Mobile API + Nginx 架构布局、API/Worker 独立识别、监控启动、服务状态未知、内存压力/OOM/进程内存、证书 30/14/7 分级、备份 SHA-256 篡改、deadman 去重/恢复、备份恢复差异审计、UNKNOWN 冻结、一次性授权保护、恢复安全门禁、文件权限、WAL/SHM 故障、恢复阶段中断、损坏当前库、应用 Release 回滚、安装幂等与回退、告警发送失败重试与恢复。所有演练不访问生产数据、真实 OSS 或付费供应商。

**未验证/待授权**：生产真实通知渠道/负责人/送达、生产 `OPS_METRICS_ENABLED`/ops-monitor.env 配置、生产只读预检、生产蓝绿/应用回滚实切、生产真实备份恢复与 OSS 恢复、`pocket48` 账户在真实 root 执行下的权限实测、外部 watchdog 配置。
