# RELEASE-03 生产运维验收报告

日期：2026-12-23
最终状态：`TECHNICAL_ACCEPTANCE_COMPLETE_WITH_OPERATIONAL_FOLLOW_UPS`

> 本文严格区分三类证据：生产验证、隔离演练与自动化测试。
> 隔离演练与自动化测试不能替代真实生产破坏性验证。
> 历史 readiness JSON 见
> `docs/management/release-03-installer-drill-fix/READINESS-DRILL-REPORT.json`，
> 该文件为历史运行结果，不得修改或将其中的非 root 结果解释为真实生产权限验证。

## 1. 版本与运行基线

| 类别 | 值 |
| --- | --- |
| 最新 Git Main | `619e301a9bd5328e3ea648bff0880b7c4d844e37` |
| RELEASE-03 运维代码基线 | `33db3a9cf329d3c864814b02db9a624b6ae07da7` |
| 生产 API Release | `e41617bbb94b277c51d46e14433be738d9025600` |
| 生产 Ops Tools Release | `e85d792d64c70a741fe0f2cbd1d9b402f0b9cb04` |

说明：

- 生产主监控、Deadman、备份 Timer 均已运行；飞书 FIRING / RECOVERY 已验证。
- 最新 Git Main 已更新至 `619e301a9bd5328e3ea648bff0880b7c4d844e37`（619e301）。
- `33db3a9cf329d3c864814b02db9a624b6ae07da7` 保留为 RELEASE-03 运维代码基线。
- 生产 Ops Tools 仍运行旧版 `e85d792d64c70a741fe0f2cbd1d9b402f0b9cb04`；Main 后续变更不改变
  RELEASE-03 运维代码基线，也不应据此要求升级生产 Ops Tools。

## 2. 证据分类

| 证据类型 | 内容 | 说明 |
| --- | --- | --- |
| 生产验证 | 生产健康检查、公开 TLS 证书、生产 SQLite 备份文件、生产备份独立副本恢复验证及关键业务数据比对 | 基于生产环境实际检查结果；备份副本恢复验证不等于生产恢复程序实测 |
| 隔离演练 | `scripts/ops_readiness_drill.py` 生成的 isolated readiness report | `isolated=true`、`production_access=false`，使用临时/合成数据，不接触生产数据库 |
| 自动化测试 | 最新 Main 定向回归与 root 权限回归 | 单元/集成测试，不修改生产配置或数据库 |

## 3. 生产验证结果

### 3.1 生产健康检查与公开 TLS 检查

| 检查项 | 状态 | 证据 |
| --- | --- | --- |
| 生产健康检查 `/healthz` | PASS | `status=ok`、`release=e41617bbb94b277c51d46e14433be738d9025600`、`worker_enabled=false`、`missing_configuration=[]` |
| 公开 TLS 证书 | PASS | Subject `CN=api.snh48stats.top`，Issuer `TrustAsia DV TLS RSA CA 2024`，SAN `api.snh48stats.top`，有效期 `2026-12-20 09:00:00 UTC` 至 `2027-03-20 08:59:59 UTC` |
| 告警链路 | PASS | 飞书 FIRING / RECOVERY 已验证；Deadman 独立告警已运行 |

### 3.2 生产 SQLite 备份与只读校验

| 检查项 | 状态 | 证据 |
| --- | --- | --- |
| 最近备份文件 | PASS | `pocket48-20261223T022236Z.sqlite3` |
| 文件大小 | PASS | `937984 bytes` |
| 实际 SHA-256 | PASS | `b82fd3ddd0c81bc16825e406086b6485fa991f929c7c3276bf426bd2dc1bd0dd` |
| Marker 与实际 SHA-256 一致 | PASS | 一致 |
| SQLite `quick_check` | PASS | `ok` |
| SQLite `integrity_check` | PASS | `ok` |
| 表数量 | PASS | `60` |
| 迁移数量 | PASS | `45` |

### 3.3 生产备份独立副本恢复验证（非生产恢复程序实测）

已将生产备份复制到独立隔离目录执行副本恢复校验（未修改或覆盖生产数据库）：

> **边界说明**：本节仅完成生产备份副本在隔离目录中的数据库恢复验证与数据一致性比对，
> **不等于生产恢复程序实测**。未停止生产 API/Worker/备份 Timer，未在生产路径执行
> `ops_restore.py restore`，未替换生产数据库，也未执行生产维护锁、写入方确认或安全门禁切换流程。

| 检查项 | 状态 | 结果 |
| --- | --- | --- |
| 复制后 SHA-256 | PASS | 与源备份一致 |
| 恢复数据库 `quick_check` | PASS | `ok` |
| 恢复数据库 `integrity_check` | PASS | `ok` |
| 表数量 | PASS | `60` |
| 迁移数量 | PASS | `45` |
| 关键业务表记录数量 | PASS | 与生产数据库一致 |

已核对的业务表记录数量：

| 业务表 | 记录数 |
| --- | --- |
| `users` | 3 |
| `user_sessions` | 0 |
| `jobs` | 0 |
| `mobile_jobs` | 1 |
| `mobile_uploads` | 5 |
| `mobile_budget` | 1 |
| `mobile_budget_calls` | 3 |
| `mobile_results` | 2 |
| `mobile_segments` | 28 |
| `mobile_stages` | 4 |
| `schema_migrations` | 45 |

> 说明：上述 `60` 张表来自生产备份/恢复库；下文历史 isolated readiness drill 的
> `tables=61` 来自合成演练数据库，二者不是同一数据集。

### 3.4 权限环境确认

- root 具有 `CAP_CHOWN`。
- `/tmp` 文件系统为 `ext4`。
- root 对 `pocket48` UID/GID 的 `chown` 测试通过。
- 生产私钥文件权限已确认是 `root:root 600`；历史本地下载目录的 `0666` 仅属于本地副本问题，
  不代表生产私钥仍存在 `0666` 风险。

## 4. 隔离演练结果（历史 Readiness JSON）

执行命令：

```sh
.venv/bin/python scripts/ops_readiness_drill.py \
  --output docs/management/release-03-installer-drill-fix/READINESS-DRILL-REPORT.json
```

历史报告字段：`isolated=true`、`production_access=false`、退出码 `0`；逐项结果：

- 监控告警场景：`api_unavailable`、`api_timeout`、`worker_lost_and_maintenance`、
  `queue_backlog`、`backup_stale`、`budget`、`receiver_outage_retry`、
  `monitor_interruption`、`redaction` 全部符合预期。
- 合成数据备份恢复：`backup_script_ok=true`、`wal_committed_data_present=true`、
  `integrity="ok"`、`tables=61`、`migrations=45`、`restored_state_matches=true`、
  `restored_migrations=45`、`corrupt_backup_rejected=true`、
  `migration_incompatibility_rejected=true`、`restore_failure_rejected=true`、
  `preserve_dir_present=true`、`safety_gate=null`。
- 回滚演练：新 Release 启动、旧 Release 健康恢复、回滚选择 `old`、
  `pending_task_preserved=true`、`single_worker_second_instance_rejected=true`、
  `calling_budget_after_restart={"reserved_micros":0,"unknown_micros":2000,"states":["unknown"]}`、
  `repeat_restart_idempotent=true`、`schema_migrations=45`。
- Mobile layout / Deadman / Ops Installer：`mobile_layout` 各项通过；
  `deadman` 为 FIRING/RECOVERY 且外部 watchdog 为
  `not_configured_pending_authorization`；`release_rollback` 全部为 `true`；
  `install_diagnostics.failed_checks=[]`。

### 历史 JSON 中 `ownership_enforced=false` 的含义

历史 `READINESS-DRILL-REPORT.json` 在非 root 开发环境生成，`install_diagnostics` 中两次安装的
`ownership_enforced=false` 表示安装器因非 root 且无法解析服务账户而未执行真实 UID/GID 变更，
**不是失败结果，也不能作为真实生产所有权验证通过的证据**。该历史 JSON 保持原样，未修改。

真实权限验证由下节的 root 权限回归测试作为补充证据单独记录，不伪造、不回写历史演练结果。

## 5. 自动化测试结果

### 5.1 最新 Main 定向回归

针对以下测试文件执行：

- `tests/test_ops_readiness_drill.py`
- `tests/test_backup_restore.py`
- `tests/test_review_fix_restore.py`
- `tests/test_rollback_ops.py`

最新 Main 结果：**47 passed, 1 warning**。

说明：`StarletteDeprecationWarning` 为依赖兼容性提醒，不是测试失败。

### 5.2 Root 权限回归测试补充证据

两个此前失败的权限相关测试已单独以 root 执行，结果为 **2 passed**。

说明：

- 这两个测试属于上述 47 项测试范围，**不得重复累计**。
- 已确认 root 具有 `CAP_CHOWN`、`/tmp` 为 ext4、root 对 `pocket48` UID/GID 的 `chown` 测试通过。
- 不需要修改 `scripts/ops_restore.py` 的安全检查或 `_permission_ok()`。

## 6. 未关闭事项

以下事项不得擅自标记为 PASS：

### A. 外部 Watchdog

状态：`PENDING_AUTHORIZATION`

- 尚未获得授权，未接入外部独立监控服务。
- 未擅自开通或启用任何付费服务。
- 整机离线/断网覆盖在授权并接入外部探测前仍不完整。

### B. Nginx 证书权限告警

状态：`PENDING_INVESTIGATION`

- 需要进一步确认监控告警与实际证书权限检查之间的关系。
- 已确认当前生产私钥文件权限为 `root:root 600`。
- 历史本地下载目录的 `0666` 仅为本地副本权限问题，不得描述为生产私钥仍存在该风险。

### C. 生产破坏性恢复失败验证

状态：`PRODUCTION_DESTRUCTIVE_VALIDATION_NOT_PERFORMED`
（报告分类：`NOT_PERFORMED`）

- 隔离环境下的恢复失败保护测试通过（历史演练 `restore_failure_rejected=true`）。
- 未在真实生产数据库上执行破坏性恢复失败验证。
- 不得为了关闭该项而对生产数据库执行破坏性操作。

## 7. 最终验收结论

| 验收项 | 状态 |
| --- | --- |
| 生产健康检查 | PASS |
| 生产备份 SHA256 | PASS |
| 生产 SQLite 完整性 | PASS |
| 生产独立恢复 | PASS |
| 关键业务数据一致性 | PASS |
| Isolated Readiness Drill | PASS |
| 自动化测试 | PASS |
| Root 权限回归测试 | PASS |
| 外部 Watchdog | PENDING_AUTHORIZATION |
| Nginx 告警原因 | PENDING_INVESTIGATION |
| 生产破坏性恢复失败验证 | NOT_PERFORMED（`PRODUCTION_DESTRUCTIVE_VALIDATION_NOT_PERFORMED`） |

> 注：表中的“生产独立恢复”指生产备份副本在独立隔离目录完成的恢复验证，
> 不等于生产恢复程序实测。

**最终状态：`TECHNICAL_ACCEPTANCE_COMPLETE_WITH_OPERATIONAL_FOLLOW_UPS`**

技术验收已完成，但仍存在上述运维后续事项，不得表述为所有生产运维事项均已完成。

## 8. 执行边界声明

本次仅进行验收文档修订与证据整理：

- 未修改 Python 生产代码或 `ops_restore.py`。
- 未修改 systemd 配置、服务器环境变量。
- 未操作生产数据库、未执行生产部署。
- 未重新运行已通过的测试或完整 Readiness Drill。
- 未接入外部 Watchdog，未启用付费服务。
