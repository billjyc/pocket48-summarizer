# RELEASE-03 生产运维验收报告

日期：2026-12-23
范围：RELEASE-03 生产只读检查与 isolated readiness drill 结果

> 本文严格区分“生产环境已通过检查”和“隔离演练结果”。完整演练报告见
> `docs/management/release-03-installer-drill-fix/READINESS-DRILL-REPORT.json`。
> 隔离演练不访问生产数据库、真实 OSS 或付费供应商，不能替代生产备份恢复验证。

## 1. 基线

- Git main：`e85d792d64c70a741fe0f2cbd1d9b402f0b9cb04`
- 生产 API Release：`e41617bbb94b277c51d46e14433be738d9025600`
- 生产 Ops Tools Release：`e85d792d64c70a741fe0f2cbd1d9b402f0b9cb04`
- 生产主监控、Deadman、备份 Timer 已运行；飞书 FIRING / RECOVERY 已验证。

## 2. 已通过的生产只读检查

| 检查项 | 结果 | 证据 |
| --- | --- | --- |
| 生产健康检查 `/healthz` | PASS | `status=ok`、`release=e41617bbb94b277c51d46e14433be738d9025600`、`worker_enabled=false`、`missing_configuration=[]` |
| 生产 TLS 证书公开信息 | PASS | Subject `CN=api.snh48stats.top`，Issuer `TrustAsia DV TLS RSA CA 2024`，SAN `api.snh48stats.top`，有效期 `2026-12-20 09:00:00 UTC` 至 `2027-03-20 08:59:59 UTC`，检查时剩余约 87.2 天 |
| 生产 TLS 证书匹配 | PASS | 线上证书 SHA-256 指纹 `CD:B9:C9:1C:D9:B9:CC:F7:78:4F:19:9C:00:63:07:71:92:C0:DE:EC:11:2C:9A:A8:86:DD:02:1B:DD:3C:94:D1` 与本地证书副本一致 |
| 告警链路 | PASS（基线声明） | 飞书 FIRING / RECOVERY 已验证；Deadman 独立告警已运行 |

## 3. 隔离演练结果

执行命令：

```sh
.venv/bin/python scripts/ops_readiness_drill.py \
  --output docs/management/release-03-installer-drill-fix/READINESS-DRILL-REPORT.json
```

结果：退出码 `0`，`isolated=true`，`production_access=false`，并逐项检查报告 JSON 中所有场景结果（不仅依赖退出码）。

### 3.1 监控告警演练（全部 PASS）

- `api_unavailable`：激活 P0、首次送达 1、重复告警 0、恢复事件与 receiver 事件符合预期。
- `api_timeout`：`reason_is_timeout=true`、`url_leaked=false`。
- `worker_lost_and_maintenance`：worker 异常检测、维护静默、恢复事件符合预期。
- `queue_backlog`：P1 激活与恢复、`user_content_redacted=true`。
- `backup_stale`：P1 激活与恢复。
- `budget`：`budget_guard` / `budget_unknown_calls` / `budget_usage_high` 激活与恢复符合预期。
- `receiver_outage_retry`：失败 1、pending 1、重试后送达、receiver 事件符合预期。
- `monitor_interruption`：P1 激活与恢复。
- `redaction`：`receiver_token_in_payloads=false`、`token_in_state=false`。

### 3.2 备份恢复演练（全部 PASS）

- `backup_script_ok=true`
- `wal_committed_data_present=true`
- `integrity="ok"`
- `tables=61`、`migrations=45`
- `restored_state_matches=true`、`restored_migrations=45`
- `corrupt_backup_rejected=true`
- `migration_incompatibility_rejected=true`
- `restore_failure_rejected=true`
- `preserve_dir_present=true`
- `safety_gate=null`（隔离目标不触发生产门禁）

### 3.3 回滚演练（全部 PASS）

- `new_release_startup_ok=true`
- `new_slot_health_ok=false`（预期故障注入）
- `old_slot_health_ok=true`
- `rollback_choice="old"`
- `old_release_restored_startup_ok=true`
- `pending_task_preserved=true`
- `single_worker_second_instance_rejected=true`
- `calling_budget_after_restart={"reserved_micros":0,"unknown_micros":2000,"states":["unknown"]}`
- `repeat_restart_idempotent=true`
- `schema_migrations=45`

### 3.4 Mobile layout / Deadman / Ops Installer（全部 PASS）

- `mobile_layout`：监控启动、数据库路径派生、独立 Worker 识别、服务状态未知、内存压力、证书检查、备份损坏检测、预检均通过。
- `deadman`：`stale_detected=true`、`first_delivered=true`、`deduplicated=true`、`recovery_delivered=true`，事件为 FIRING / RECOVERY，外部 watchdog 仍为 `not_configured_pending_authorization`。
- `release_rollback`：`install_installed=true`、`install_idempotent=true`、`application_rollback=true`、`database_unchanged=true`、`safety_gate_unchanged=true`。
- `install_diagnostics.failed_checks=[]`，两次安装 returncode 均为 0。

### 3.5 本次演练权限修复验证

- isolated drill 根目录与恢复目标父目录使用 `0711`：允许 `pocket48` 服务账户遍历，但不允许枚举目录内容。
- 隔离恢复显式指定独立 `backup_dir`，避免恢复逻辑将目标父目录改为 `0750` 后阻断服务账户遍历。
- `TemporaryDirectory` 退出时正常清理，无临时残留。
- Mock receiver 已处理 `BrokenPipeError` / `ConnectionResetError`，完整演练 stderr 无 BrokenPipe traceback。
- 说明：本地验证环境为非 root，报告 `ownership_enforced=false`；真实 `root` + `pocket48` 的 UID/GID 强制校验仍需在生产主机的隔离演练中确认。

## 4. 尚未执行 / 阻塞的生产检查

以下项目需要生产 SSH 只读访问或生产备份副本，当前未执行，不能标记为通过：

| 类别 | 状态 | 说明 |
| --- | --- | --- |
| 最近生产 SQLite 备份、SHA-256、marker、迁移版本 | 未执行 | 当前本机无生产 SSH 密钥，无法读取 `/var/backups/pocket48-mobile` |
| 生产备份副本隔离恢复演练 | 未执行 | 未取得生产备份文件；已用本地隔离演练验证恢复工具与失败保护逻辑 |
| 生产 WAL 数据完整性检查 | 未执行 | 需在生产只读快照上执行 |
| 生产恢复失败不覆盖生产库验证 | 未执行（隔离环境已通过） | 隔离演练 `restore_failure_rejected=true`，生产路径未触碰 |
| Nginx 证书权限告警实际原因 | 待生产确认 | 需检查 `/etc/nginx/conf.d/pocket48-api.conf` 与证书目录/文件权限；当前公开 TLS 证书有效 |
| 外部 Watchdog 接入 | 未启用 | 未授权、未启用任何付费服务；建议使用独立外部主机/免费调度器探测 healthz |

## 5. 结论

- **隔离演练：PASS（全部场景逐项通过）**。
- **生产只读网络检查：PASS（healthz 与公开 TLS 证书）**。
- **生产备份/WAL/恢复/Nginx 权限完整验收：PENDING（等待只读访问或生产侧输出）**。
- 生产环境未修改：未改配置、数据库、systemd 服务、真实备份或证书。
