# RELEASE-03 后续验收报告：飞书告警异常与 G4B Migration 046 恢复兼容性

日期：2026-12-23
验收范围：飞书 `feishu_code_11232` 调查、Migration 046 备份恢复与版本兼容性审查、针对性自动化测试

> 执行边界：本任务为只读代码审查、临时隔离测试和文档整理；未修改生产代码、生产配置、生产数据库或 systemd 服务；未创建真实授权、未执行真实付费调用、未修改付费功能开关、未调用真实飞书 Webhook。生产日志原文未包含在本仓库内，本报告基于已观测日志错误码 `feishu_code_11232`、当前 Main 代码和飞书官方文档进行分析。

## 0. 版本定义（不得混用）

| 定义 | 值 | 含义 |
| --- | --- | --- |
| Git Main HEAD | `28073da09ffbef5b0e9afd2af4c8d0ad171fc136`（`28073da`） | 本报告修订时仓库 `main` 的最新合并提交，仅代表代码仓库最新状态，会随合并更新 |
| RELEASE-03 Ops Tools 代码基线 | `bb274f4d6ee98e23d73c2fbbcf7ba4fbbf90bae2`（`bb274f4`） | 含 G4B multi-batch authorization 与 `ops_restore` 046 授权快照/审计/门禁实现的代码基线，不等同于生产实际运行版本 |
| 生产实际运行 Release | **未在本次检查中确认** | 需按 3.4 节从生产 systemd `ExecStart` 解析并核验实际 Release 根目录；在取得生产证据前 R-06 保持 `PENDING_PRODUCTION_VERIFICATION` |

三者关系：`bb274f4` 是本次 RELEASE-03 Ops Tools 代码基线；Git Main HEAD `28073da` 是仓库当前最新状态；生产实际运行 Release 必须由生产机只读核验确定，不得用 Git Main SHA 或代码基线 SHA 推测。

## 1. 结论摘要

| 领域 | 结论 | 状态 |
| --- | --- | --- |
| 飞书 `feishu_code_11232` 含义 | 飞书自定义机器人频率限制（frequency limited），官方说明单租户单机器人 100 次/分钟、5 次/秒，整点/半点系统压力时也可能触发 | 已确认 |
| 当前飞书响应识别与重试 | HTTP 2xx + 合法 JSON + `code != 0` 被识别为失败并进入重试；观察到的错误码来自此分支，不会误判为成功，不输出 Webhook/Token | PASS（带运维风险） |
| worker_unhealthy 触发/恢复 | 服务 inactive/failed、状态未知、切换中、缺少心跳/就绪标记、心跳超时可触发；维护期抑制；恢复由条件消失触发 | PASS（带低/中风险） |
| 告警重复/丢失/错误恢复 | 正常路径有 pending 去重与 recovery_enqueued；发现高风险 1 项（R-02）、中风险 3 项（R-01、R-03、R-04）、低/中风险 1 项（R-05），详见 2.4 | 需跟进 |
| Migration 046 数据备份与恢复 | 备份保留 grants/events；当前 Main 的 `ops_restore` 校验、快照恢复、审计与安全门禁覆盖 046；隔离回环验证通过 | PASS |
| 新旧版本兼容 | 旧 Release 回滚脚本会拒绝 046 schema 且不修改数据库/门禁；当前 Main 的 `ops_restore` 覆盖 046 校验、恢复差异审计与安全门禁；旧版本脚本仅在版本不匹配且混用 migrations 时存在审计缺口 | 代码兼容通过；生产版本待核验 |
| 生产 Ops Tools 046 兼容性（R-06） | 仓库与已有部署记录不足以确认生产实际运行版本；不得将 Git Main HEAD 或 RELEASE-03 Ops Tools 代码基线 `bb274f4` 直接当作生产实际版本 | PENDING_PRODUCTION_VERIFICATION |
| 授权记录与审计事件完整性 | append-only 触发器、幂等键/摘要、状态校验、事件完整性校验、恢复差异审计通过 | PASS |
| 恢复失败保护 | 损坏备份、校验失败、审批/门禁、写入方检查、故障注入和切换失败保护测试通过 | PASS |
| 5 元单次预算门禁 | 单任务/单批次 5 元上限、预算账本一致性、fail-closed 路径通过；多批次累计超过 5 元为业务确认的预期行为（不设跨批次累计上限） | PASS（策略 CONFIRMED_BY_BUSINESS） |
| Worker 独立运行和单作业保护 | 独立 worker 识别、单实例锁、lease 恢复、单活跃任务/未结算调用门禁通过 | PASS |
| G4B 正式授权启用条件 | **有条件具备进入准备/启用阶段（Conditional GO）**；须先完成第 6 节“仍需处理”事项，不因本次文档修订提升为 GO | 有条件通过 |

## 2. 飞书告警异常调查

### 2.1 错误码 11232 的官方含义

飞书官方《自定义机器人使用指南》与通用错误码文档说明：

- `11232` 为 **frequency limited（频率限制）**。
- 自定义机器人频率控制为单租户单机器人 **100 次/分钟、5 次/秒**。
- 官方明确提示：整点、半点等高峰时段（如 10:00、17:30）可能因飞书系统压力触发 `11232` 限流，导致消息发送失败。
- 因此生产日志中的 `feishu_code_11232` 表示：飞书接受了 HTTP 请求并返回合法 JSON，但业务码为 11232，消息未被飞书接收，而不是本地网络超时或 Webhook 鉴权错误。

参考：飞书开放平台自定义机器人使用指南、通用错误码文档（见文末参考链接）。

### 2.2 响应处理与重试逻辑

| 位置 | 行为 |
| --- | --- |
| `src/pocket48_summarizer/alert_notify.py:147-161` | `_verify_feishu_response` 检查空响应、JSON、`code` 是否为整数；`code != 0` 返回 `(False, f"feishu_code_{code}")`，11232 因此被判定为发送失败。 |
| `src/pocket48_summarizer/alert_notify.py:164-230` | `send_feishu_alert` 发送 POST；HTTP 非 2xx、超时、TLS、连接失败、非法 JSON 等均返回脱敏错误码；只返回错误码，不拼接 Webhook URL、Token 或异常字符串。 |
| `src/pocket48_summarizer/ops_monitor.py:2097-2171` | 主监控 `_dispatch_pending` 对失败增加 `attempts`，记录 `last_error=feishu_code_11232`，按指数退避设置 `next_attempt_ms`；默认参数见 `ops_monitor.py:168-170`：最多 5 次，基础 60s，最大 900s（60/120/240/480s 退避，5 次失败后进入 Dead Letter）。失败日志只输出 key/event/attempt/error（`ops_monitor.py:2139-2145`），不泄漏敏感信息。 |
| `scripts/ops_deadman.py:52-62, 177-224` | Deadman 复用同一个 `alert_notify.send_feishu_alert`；默认最多 3 次，基础 60s，二次退避 120s（`2^(attempts-1)`），第 3 次失败进入 Dead Letter。Deadman 的状态、队列和 Dead Letter 独立存放。 |

**已确认**：

- `feishu_code_11232` 不会被视为成功，不会丢失重试机会（在重试上限内）。
- 主监控在失败期间不会因为同一告警再次入队而重复发送；pending 中同 key/event/first_seen/renotify 会去重（`ops_monitor.py:2060-2095`），活动告警在 pending 未完成前不会重复入队（`ops_monitor.py:2271-2284`）。
- 错误日志与状态文件不包含 Webhook URL、Token；已有测试覆盖。

### 2.3 worker_unhealthy 触发与恢复过程

- 维护文件存在时直接抑制采集（`ops_monitor.py:985-986`；默认抑制键包括 `worker_unhealthy`、`worker_heartbeat_stale`、`queue_backlog`，见 `ops_monitor.py:171-175`）。维护期间不会把已有告警错误标记为恢复（`ops_monitor.py:2301-2302`）。
- 触发条件（`ops_monitor.py:984-1106`）：
  - systemd 状态为 `inactive` / `failed` → `worker_unhealthy`（`P1`，`reason=process_lost`）。
  - systemd 查询失败/未知状态（`not_found`、`query_failed`、`unavailable`、`timeout`、`permission_denied`、`systemd_unavailable`、`unknown`）→ `worker_unhealthy`（`reason=service_status_unknown`）。
  - `deactivating` / `reloading` 且无维护标记 → `worker_unhealthy`（`reason=transitioning`）。
  - 缺少心跳/就绪标记 → `worker_unhealthy`（`heartbeat_missing` / `worker_not_running`）。
  - 心跳文件不可读或超时 → `worker_heartbeat_stale`。
- 恢复：当上述条件消失（worker active 且心跳新鲜）且不在维护抑制中时，`_process_alerts` 为不再活动的告警入队一次 RECOVERY（`ops_monitor.py:2298-2325`），并通过 `recovery_enqueued` 避免重复恢复发送。
- **边界风险（低/中）**：`service_state == "activating"` 时直接返回空告警列表（`ops_monitor.py:1041-1042`）。若此前 `worker_unhealthy` 正在 firing，worker 重启进入 `activating` 时会先产生一次 RECOVERY；若随后启动失败，又会再次 FIRING。这会造成短暂错误恢复/告警抖动，建议增加连续确认或 activating 宽限期。

### 2.4 重复发送、错误恢复与告警丢失风险

| 编号 | 风险 | 等级 | 证据与影响 | 修复建议 |
| --- | --- | --- | --- | --- |
| R-01 | 飞书 11232 限流导致主监控/Deadman 告警延迟 | 中 | 官方限流 + 本代码重试退避；主监控约 15 分钟内最多 5 次，Deadman 约 3 分钟内 3 次；监控 Timer 每分钟触发，可能在整点/半点与飞书高峰叠加。不会误判成功，但 P1 告警可能延迟或进入 Dead Letter。 | 为告警发送增加轻微抖动/错峰；避免整点集中；对 11232 使用更长退避或特殊重试策略；增加 Dead Letter 指标/告警。 |
| R-02 | **Deadman 进入 Dead Letter 后，主监控持续失联期间不再重发 FIRING** | **高（运维可观测性）** | `scripts/ops_deadman.py:148-166` 仅在 `status != "stale"` 或 `last_notified_ms is not None` 且间隔达 1 小时时入队；失败/Dead Letter 分支（`ops_deadman.py:205-218`）不更新 `last_notified_ms`，也不改变状态。因此首次 FIRING 连续 3 次失败进入 Dead Letter 后，只要 `status` 仍为 `stale` 且 `last_notified_ms is None`，后续运行不会再次发送 FIRING，直到状态恢复后再次变 stale。 | 失败/Dead Letter 时记录 `last_attempt_ms` 或 Dead Letter 重试锚点；在仍 stale 时按间隔重新入队；增加 Dead Letter 独立重放/告警；补充测试。 |
| R-03 | FIRING 重试期间告警恢复，可能先发 RECOVERY、随后补发 FIRING | 中 | 主监控 pending 中旧 FIRING 的 `next_attempt_ms` 未到期时被跳过，而新 RECOVERY `next_attempt_ms=now` 会先发送（`ops_monitor.py:2106-2109, 2306-2324`）；Deadman 同样按 pending 顺序跳过未到期 FIRING、先发送 recovery（`ops_deadman.py:168-180`）。之后旧 FIRING 到期仍可能发送，造成顺序倒置和额外消息。 | 告警恢复时取消同一 key 的未发送 FIRING，或保证 RECOVERY 的 `next_attempt_ms` 不早于该 key 的 FIRING；增加“恢复发生在退避期间”的回归测试。 |
| R-04 | 主监控 RECOVERY 进入 Dead Letter 后无自动重发 | 中 | `ops_monitor.py:2146-2164` 的 Dead Letter 分支只对 firing 设置 `last_notified_ms` / `last_delivery`；recovery 被记录 Dead Letter 后 `resolved_notified_ms` 仍为空，且后续不会重新入队 RECOVERY。 | 为 recovery Dead Letter 提供周期性重试或人工重放机制；在状态中明确 `recovery_dead_letter`。 |
| R-05 | `worker_unhealthy` 在 `activating` 阶段短暂错误恢复 | 低/中 | `ops_monitor.py:1041-1042` 对 activating 返回空告警，可能触发 RECOVERY 后再 FIRING。 | activating 多次连续确认或宽限期内不产生恢复。 |

### 2.5 生产影响

- 当前观察到的 `feishu_code_11232` 属于外部限流，不是授权数据损坏或本地凭据错误。
- 主监控重试不会输出 Webhook URL/Token；无需修改生产 Webhook 或密钥。
- 由于 R-02 可能导致主监控长时间故障期间 Deadman 告警丢失，建议将 R-02/R-03 修复列入 G4B 正式启用前的运维加固项；本报告不修改生产代码。

## 3. Migration 046 恢复兼容性审查

### 3.1 数据结构与授权语义

| 检查点 | 证据 | 结论 |
| --- | --- | --- |
| 授权批次表 `mobile_authorization_grants`、审计事件表 `mobile_authorization_events`、状态约束、append-only 触发器 | `src/pocket48_summarizer/migrations/046_mobile_authorization_grants.sql:5-76` | grants 禁止 DELETE，consumed/revoked/expired 终态禁止 UPDATE；events 禁止 UPDATE/DELETE；字段有长度、JSON scope、时间与状态一致性 CHECK。 |
| 历史 legacy 授权保留与回填 | `046_mobile_authorization_grants.sql:78-118` | 只在旧 `mobile_g4b_authorization#1` 已 consumed 时回填 generation=1 的 legacy 记录及 consumed 事件；不会修改 legacy 表；新库不产生免费授权。 |
| 授权发放、额度、幂等键 | `src/pocket48_summarizer/mobile/authorization.py:531-688` | 强制 schema 完整（`authorization.py:178-202`）；`issue_key` 唯一并以 `request_digest` 做幂等重放/冲突拒绝（`569-580`）；单批额度不得超过账本限额（`598-604`）；只允许一个 available 批次（`637-645`）；发放写 `issued` 审计事件（`670-679`）。 |
| 授权消费与单作业保护 | `authorization.py:960-1077`；`authorization.py:261-290` | 同一事务内校验 restore safety gate、预算门禁、单活跃任务/lease/未结算调用（`977-994`），只消费最新 generation 的 available 批次，条件 UPDATE 防止并发重复消费（`1018-1038`），写 `consumed` 事件（`1039-1049`）。 |
| 幂等重放保护 | `authorization.py:1080-1108` | replay 校验 consumed 状态、owner、job 关联；缺失/tampered 授权返回 `authorization_gate_unavailable` fail-closed。 |
| 授权额度与剩余额度 | `src/pocket48_summarizer/mobile/budget.py:163-248, 310-340, 393-417` | 授权任务按 `max_budget_micros` 单任务上限预留/结算；缺授权或异常授权不静默回退；预算账本一致性由 `_check_integrity` 校验（`budget.py:129-151`）。 |
| 5 元单次门禁 | `src/pocket48_summarizer/config.py:24-26, 171`；`budget.py:44-45, 201-248` | 配置上限 `MAX_MOBILE_BUDGET_CNY = 5.0`；单任务/单批次授权额度不得超过 5,000,000 micros；`test_budget_cannot_exceed_five_cny_or_use_unbounded_llm` 等通过。 |

**预算策略（已确认：`CONFIRMED_BY_BUSINESS`）**：业务已确认不设置跨批次累计预算上限；每个授权批次单次作业最高 5 元；多批次累计消费超过 5 元是允许的预期行为，不是待解决缺陷，不需要新增全局累计预算限制。测试 `tests/test_mobile_authorization_grants.py::test_multiple_batches_cumulative_spend_exceeds_twenty_cny` 验证 5 个批次累计花费 25 元且 `guard_state=ok`，与已确认策略一致；现有单次 5 元预算门禁及 fail-closed 保护保持不变并已验证。

### 3.2 SQLite 备份与 ops_restore

| 检查点 | 证据 | 结论 |
| --- | --- | --- |
| 在线 SQLite 备份 | `scripts/backup_sqlite.py:31-130` | 使用 SQLite `source.backup(target)` 生成一致性副本，包含 046 表、触发器、事件及 WAL 已提交数据；校验 `integrity_check`、`foreign_key_check`，写 SHA-256 marker，文件 `0600`。 |
| 备份校验 | `scripts/ops_restore.py:360-391, 417-471, 494-504` | 先校验 SQLite 完整性/外键/迁移；若备份包含目标 migrations 目录不存在的迁移（如 046 备份交给旧版本目录）直接拒绝；校验预算账本与调用一致性；存在 `mobile_authorization_grants` 时执行 `_authorization_snapshot` 完整性检查并限制最多一个 available 批次。 |
| 授权快照完整性 | `scripts/ops_restore.py:162-352` | 校验 grant 字段、policy/state/scope/budget/时间边界、终态字段一致性、consumed job/owner 关联、generation 连续、events 归属与状态事件完整性、issue_key/request_digest 成对出现。 |
| 恢复差异审计 | `scripts/ops_restore.py:705-762, 932-961` | 比较 current/backup 的 grants 与 events 新增、删除、字段变化、状态迁移和当前完整性错误；授权差异置为 `blocking=true`，不会静默忽略授权记录或审计历史。 |
| 恢复安全门禁 | `scripts/ops_restore.py:1686-1711, 1739-1772, 1926-2036` | 恢复前保存 current 数据库快照到 preserve 目录；生产恢复有差异/风险时需要 `--confirm-production`、灾难恢复授权与计划，并设置持久 restore safety gate；失败在切换前保护原库，切换后失败保留 journal/门禁并阻止付费能力。 |
| 隔离恢复回环 | 临时隔离脚本（不接触生产） | 含 046 available grant + issued event 的数据库：`verify_backup` 通过（migrations=46）；`restore_backup(isolate=True)` 成功；恢复后 grant/event 完整，目标文件 `0600`。 |
| 旧备份兼容边界 | 临时隔离脚本 + `ops_restore.py:384-391, 705-762, 960-961` | 带 046 的备份交给缺少 046 的旧 migrations 目录时被 `VerifyError` 拒绝；将缺少 046 表的旧备份恢复到当前 046 数据时，`verify_backup` 仅按“备份迁移是目标迁移子集”允许，但 `audit_restore_diff` 检出授权差异并置 `blocking=true`，生产恢复必须走灾难恢复授权并落持久门禁；新版本应用还会因 `_schema_ready` 缺少 046 而 fail-closed。未发生静默丢失。 |

### 3.3 rollback_mobile_release.py 兼容性

- `scripts/rollback_mobile_release.py:174-190` 在回滚前读取当前数据库 `schema_migrations`，若包含目标 Release migrations 目录不存在的迁移（例如 046），直接拒绝，并给出 `Migration 046 cannot be reverted: keep the current release with paid capabilities disabled or deploy a 046-compatible forward fix` 提示。
- 拒绝发生在 systemd drop-in 改写、服务重启和数据库变更之前；现有测试 `tests/test_review_fix_mobile_ops.py::test_rollback_mobile_release_refuses_pre_046_and_preserves_forward_recovery_state` 验证回滚失败时数据库 SHA-256、restore gate SHA-256、046 migration、legacy 授权和预算账本全部保持不变。
- 因此**应用回滚到 pre-046 旧 Release 不会破坏或静默删除 046 授权数据**。

### 3.4 生产 Ops Tools 046 兼容性与 R-06 核验状态

**R-06 状态：`PENDING_PRODUCTION_VERIFICATION`（未确认前不得标记 CLOSED）。**

- **仓库/部署记录检查结果**：
  - 评审代码基线 `bb274f4d6ee98e23d73c2fbbcf7ba4fbbf90bae2` 的 `scripts/ops_restore.py` 已包含：`_authorization_snapshot` 与 `mobile_authorization_grants` / `mobile_authorization_events` 校验（`scripts/ops_restore.py:162-352, 494-504`）、恢复差异审计（`705-762, 932-961`）及 restore safety gate（`1686-1711, 1739-1772`）。
  - 仓库历史验收记录曾记录生产 Ops Tools 基线为 `e85d792`（`docs/management/release-03-production-acceptance/ACCEPTANCE-REPORT.md`），后续部署记录/基线提及 `bb274f4`；但本次检查未取得生产主机实时只读输出、安装日志或实际 Release 文件哈希证据。**Git Main HEAD、RELEASE-03 Ops Tools 代码基线 `bb274f4` 与生产实际运行 Release 三者不同**，不得将前两者直接当作生产实际运行版本，因此不能直接标记 R-06 CLOSED。
  - 生产环境实际 `WorkingDirectory` 可能为 `/opt/pocket48-mobile`。**API Release 路径规则**：必须位于 `/opt/pocket48-mobile/releases/<release-sha>`；**Ops Tools Release 路径规则**：实际部署可位于 `/opt/pocket48-mobile/ops-tools/<release-sha>`，并兼容 Ops 脚本位于 `/opt/pocket48-mobile/releases/<release-sha>` 的合法布局。**不得用 WorkingDirectory 或 Git SHA 猜测 Release 根目录**，必须分别从 API、Ops Monitor、Deadman 三个单元的 `ExecStart` 实际执行路径独立解析，并允许三个服务使用不同版本。
  - 备份工具 `backup_sqlite.py` 使用 SQLite 在线整库备份，无 046 专用结构变更；恢复工具、回滚工具与运行中 Release 必须使用兼容版本。
- **旧版本风险（条件性）**：历史 `e85d792:scripts/ops_restore.py` 中不存在 `mobile_authorization_grants` / `_authorization_snapshot` 审计逻辑（0 处匹配）。若生产实际仍运行旧 Ops Tools，却将新 Release 的 migrations 目录传给旧 `ops_restore.py`，可能绕过 046 授权记录/审计事件差异告警；若使用旧 Release 自身不含 046 的 migrations 目录，则会因 046 迁移缺失拒绝 046 备份，不会静默接受。
- **生产只读核验命令**（需所有者在生产机执行并保存脱敏输出；本任务未执行；路径解析失败、目录不存在、目录不在预期 Root 下均 fail-closed）：

```bash
set -euo pipefail
MOBILE_ROOT="${POCKET48_MOBILE_ROOT:-/opt/pocket48-mobile}"
RELEASES_ROOT_RAW="$MOBILE_ROOT/releases"
OPS_TOOLS_ROOT_RAW="$MOBILE_ROOT/ops-tools"
RELEASES_ROOT="$(readlink -f "$RELEASES_ROOT_RAW" 2>/dev/null || printf '%s' "$RELEASES_ROOT_RAW")"
OPS_TOOLS_ROOT="$(readlink -f "$OPS_TOOLS_ROOT_RAW" 2>/dev/null || printf '%s' "$OPS_TOOLS_ROOT_RAW")"
BACKUP_LIB="${POCKET48_BACKUP_LIB:-/usr/local/lib/pocket48-mobile}"
BACKUP_DATA_DIR="${POCKET48_BACKUP_DATA_DIR:-/var/backups/pocket48-mobile}"
SYSTEMCTL_BIN="${POCKET48_SYSTEMCTL_BIN:-systemctl}"

fail_closed() { echo "FAIL_CLOSED: $*" >&2; exit 1; }

regex_escape() { printf '%s' "$1" | sed 's/[][\\.^$*+?(){}|]/\\&/g'; }
ROOT_RE="$(regex_escape "$MOBILE_ROOT")"

exec_start_of() {
  local unit="$1" value
  value="$("$SYSTEMCTL_BIN" show -p ExecStart --value "$unit")"
  [ -n "$value" ] || fail_closed "$unit ExecStart is empty"
  printf '%s\n' "$value"
}

require_executable() {
  local unit="$1" exec_start="$2" path
  path="$(printf '%s\n' "$exec_start" | grep -oE 'path=[^ ;]+' | head -n1 | cut -d= -f2- || true)"
  if [ -z "$path" ]; then
    path="$(printf '%s\n' "$exec_start" | grep -oE "$ROOT_RE/(releases|ops-tools)/[0-9a-fA-F]{7,40}/[^ ;]+" | head -n1 || true)"
  fi
  [ -n "$path" ] || fail_closed "$unit ExecStart has no executable path"
  [ -x "$path" ] || fail_closed "$unit executable missing/not executable: $path"
  printf '%s\n' "$path"
}

resolve_release_root() {
  local unit="$1" kind="$2" exec_start pattern
  exec_start="$(exec_start_of "$unit")"
  if [ "$kind" = "api" ]; then
    pattern="$ROOT_RE/releases/[0-9a-fA-F]{7,40}"
  else
    pattern="$ROOT_RE/(ops-tools|releases)/[0-9a-fA-F]{7,40}"
  fi
  local -a candidates=()
  while IFS= read -r line; do
    [ -n "$line" ] && candidates+=("$line")
  done < <(
    printf '%s\n' "$exec_start" \
      | grep -oE "$pattern" \
      | sort -u || true
  )
  [ "${#candidates[@]}" -eq 1 ] \
    || fail_closed "$unit expected exactly one $kind release root in ExecStart, got ${#candidates[@]}"
  local candidate="${candidates[0]}" resolved
  [ -d "$candidate" ] || fail_closed "$unit release directory missing: $candidate"
  resolved="$(readlink -f "$candidate")"
  if [ "$kind" = "api" ]; then
    case "$resolved" in
      "$RELEASES_ROOT"/*) ;;
      *) fail_closed "$unit API release outside $RELEASES_ROOT: $resolved" ;;
    esac
  else
    case "$resolved" in
      "$OPS_TOOLS_ROOT"/*|"$RELEASES_ROOT"/*) ;;
      *) fail_closed "$unit Ops Tools release outside allowed roots: $resolved" ;;
    esac
  fi
  [ -d "$resolved" ] || fail_closed "$unit resolved release is not a directory: $resolved"
  require_executable "$unit" "$exec_start" >/dev/null
  printf '%s\n' "$resolved"
}

# 1) 只读记录各单元 WorkingDirectory/ExecStart，并分别从 ExecStart 解析实际 Release 根目录。
#    三个服务可使用不同版本，不要求 API/Monitor/Deadman 的 SHA 相同。
"$SYSTEMCTL_BIN" cat pocket48-ops-monitor-mobile.service \
  pocket48-ops-deadman-mobile.service pocket48-mobile-backup.service
"$SYSTEMCTL_BIN" show -p WorkingDirectory -p ExecStart \
  pocket48-mobile-api.service \
  pocket48-ops-monitor-mobile.service \
  pocket48-ops-deadman-mobile.service
API_RELEASE="$(resolve_release_root pocket48-mobile-api.service api)"
MON_ROOT="$(resolve_release_root pocket48-ops-monitor-mobile.service ops)"
DEADMAN_ROOT="$(resolve_release_root pocket48-ops-deadman-mobile.service ops)"
printf 'API_RELEASE=%s\nOPS_MONITOR_RELEASE=%s\nOPS_DEADMAN_RELEASE=%s\n' \
  "$API_RELEASE" "$MON_ROOT" "$DEADMAN_ROOT"

# 2) 分别核验 API、Ops Monitor、Ops Deadman 实际根目录下的脚本与 Migration 046；
#    任何路径缺失、脚本缺失、046 兼容性不足均 fail-closed。
for item in "API:$API_RELEASE" "OPS_MONITOR:$MON_ROOT" "OPS_DEADMAN:$DEADMAN_ROOT"; do
  label="${item%%:*}"
  root="${item#*:}"
  echo "== $label $root =="
  for rel in \
    scripts/ops_restore.py \
    scripts/rollback_mobile_release.py \
    scripts/backup_sqlite.py \
    scripts/ops_deadman.py \
    src/pocket48_summarizer/migrations/046_mobile_authorization_grants.sql; do
    [ -f "$root/$rel" ] || fail_closed "$label missing $root/$rel"
  done
  for pattern in \
    'def _authorization_snapshot' \
    'mobile_authorization_grants' \
    'mobile_authorization_events' \
    'def audit_restore_diff' \
    'restore_gate_payload' \
    'GATE_FILENAME'; do
    grep -qF "$pattern" "$root/scripts/ops_restore.py" \
      || fail_closed "$root/scripts/ops_restore.py missing $pattern"
  done
  grep -qE '046_|Migration 046 cannot be reverted|_schema_versions|incompatible' \
    "$root/scripts/rollback_mobile_release.py" \
    || fail_closed "$root/scripts/rollback_mobile_release.py lacks 046/incompatible guard"
  grep -qF 'source.backup(target)' "$root/scripts/backup_sqlite.py" \
    || fail_closed "$root/scripts/backup_sqlite.py lacks SQLite online backup"
  grep -qF 'integrity_check' "$root/scripts/backup_sqlite.py" \
    || fail_closed "$root/scripts/backup_sqlite.py lacks integrity_check"
  grep -qF 'foreign_key_check' "$root/scripts/backup_sqlite.py" \
    || fail_closed "$root/scripts/backup_sqlite.py lacks foreign_key_check"
  sha256sum "$root/scripts/ops_restore.py" \
    "$root/scripts/rollback_mobile_release.py" \
    "$root/scripts/backup_sqlite.py" \
    "$root/scripts/ops_deadman.py" \
    "$root/src/pocket48_summarizer/migrations/046_mobile_authorization_grants.sql"
done

# 3) 检查实际安装的备份工具与备份 systemd 单元来源一致
[ -f "$BACKUP_LIB/backup_sqlite.py" ] || fail_closed "missing $BACKUP_LIB/backup_sqlite.py"
[ -f "$BACKUP_LIB/backup-sqlite.sh" ] || fail_closed "missing $BACKUP_LIB/backup-sqlite.sh"
matched_backup=0
for root in "$API_RELEASE" "$MON_ROOT" "$DEADMAN_ROOT"; do
  if cmp -s "$BACKUP_LIB/backup_sqlite.py" "$root/scripts/backup_sqlite.py"; then
    matched_backup=1
  fi
done
[ "$matched_backup" -eq 1 ] || fail_closed "installed backup_sqlite.py differs from all actual releases"
grep -qF 'source.backup(target)' "$BACKUP_LIB/backup_sqlite.py" \
  || fail_closed "installed backup_sqlite.py lacks SQLite online backup"
grep -qF 'integrity_check' "$BACKUP_LIB/backup_sqlite.py" \
  || fail_closed "installed backup_sqlite.py lacks integrity_check"
BACKUP_EXEC="$("$SYSTEMCTL_BIN" show -p ExecStart --value pocket48-mobile-backup.service)"
printf '%s\n' "$BACKUP_EXEC" | grep -qF "$BACKUP_LIB/backup-sqlite.sh" \
  || fail_closed "backup service ExecStart does not use $BACKUP_LIB/backup-sqlite.sh"
sha256sum "$BACKUP_LIB/backup_sqlite.py" "$BACKUP_LIB/backup-sqlite.sh"

# 4) 只读校验最新备份（不修改数据库；使用实际 API Release 的 Python/ops_restore/migrations）
[ -x "$API_RELEASE/.venv/bin/python" ] || fail_closed "missing $API_RELEASE/.venv/bin/python"
[ -f "$BACKUP_DATA_DIR/last-success.json" ] || fail_closed "missing $BACKUP_DATA_DIR/last-success.json"
BACKUP_FILENAME="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["filename"])' "$BACKUP_DATA_DIR/last-success.json")"
[ -f "$BACKUP_DATA_DIR/$BACKUP_FILENAME" ] || fail_closed "backup file missing: $BACKUP_DATA_DIR/$BACKUP_FILENAME"
MIGRATIONS_DIR="$API_RELEASE/src/pocket48_summarizer/migrations"
[ -f "$MIGRATIONS_DIR/046_mobile_authorization_grants.sql" ] \
  || fail_closed "Migration 046 missing in $MIGRATIONS_DIR"
"$API_RELEASE/.venv/bin/python" "$API_RELEASE/scripts/ops_restore.py" verify \
  --backup "$BACKUP_DATA_DIR/$BACKUP_FILENAME" \
  --migrations-dir "$MIGRATIONS_DIR" --json
```

**本地可重复路径解析验证（不访问生产）**：将上述脚本保存为 `/tmp/verify-r06.sh`，用临时目录与伪 `systemctl` 覆盖 `POCKET48_MOBILE_ROOT`、`POCKET48_BACKUP_LIB`、`POCKET48_BACKUP_DATA_DIR`、`POCKET48_SYSTEMCTL_BIN`，可重复验证以下场景：

| 场景 | 夹具 / ExecStart | 预期 |
| --- | --- | --- |
| API 使用 releases、Monitor/Deadman 使用 ops-tools | API=`releases/<api-sha>`，Monitor/Deadman=`ops-tools/<mon-sha>` | PASS，分别输出不同根目录 |
| 三个服务使用不同版本 | API/Monitor/Deadman 各自 SHA 不同 | PASS，独立解析，不强制 SHA 相同 |
| Ops 脚本合法旧布局 | Monitor/Deadman ExecStart 指向 `releases/<sha>` | PASS |
| API 指向 ops-tools 或 WorkingDirectory 猜测路径 | API ExecStart 不含 `releases/<sha>` | FAIL_CLOSED |
| 路径缺失 | ExecStart 指向不存在的目录 | FAIL_CLOSED |
| 路径越界 | symlink 解析到允许 Root 之外 | FAIL_CLOSED |
| ExecStart 存在多个候选路径 | 同一 unit ExecStart 出现两个不同版本的 release root | FAIL_CLOSED |

**核验通过标准**：API Release 从 `pocket48-mobile-api.service` ExecStart 独立解析且位于 `/opt/pocket48-mobile/releases/<sha>`；Ops Monitor 与 Deadman 分别从各自 unit ExecStart 独立解析且位于 `/opt/pocket48-mobile/ops-tools/<sha>`（或兼容的 `/opt/pocket48-mobile/releases/<sha>`）；三个服务可处于不同版本；各实际根目录存在必要脚本、046 Migration 与兼容性符号；安装的 `backup_sqlite.py` 与实际 Release 一致且备份单元 ExecStart 指向安装的 `backup-sqlite.sh`；最新备份 `verify` 返回 `integrity=ok` 且无授权完整性错误。以上输出（脱敏）记录留档后，才可将 R-06 标记为 CLOSED；否则保持 `PENDING_PRODUCTION_VERIFICATION`。

### 3.5 恢复失败保护与测试结论

- 已覆盖：损坏备份拒绝且目标不变、迁移不兼容拒绝、预算账本不一致拒绝、写入方/锁/journal/权限检查、生产确认与灾难恢复门禁、切换前故障注入不触碰目标、切换后失败保留 journal/门禁、WAL/SHM 隔离、根权限回归。
- 未在真实生产数据库上执行破坏性恢复失败验证（沿用之前的 `PRODUCTION_DESTRUCTIVE_VALIDATION_NOT_PERFORMED` 边界）；本任务未操作生产数据库。

## 4. 自动化测试执行结果

未重复执行完整 Readiness Drill；未调用真实飞书 Webhook、真实付费供应商或生产数据库。

### 4.1 飞书告警与监控测试

```sh
.venv/bin/python -m pytest -q tests/test_alert_feishu.py tests/test_ops_monitor.py
```

结果：**47 passed, 18 warnings in 25.29s**（warnings 为 pytest 临时目录清理/既有告警，不影响断言；非失败）。

覆盖：飞书 `code` 业务响应成功/非零失败、HTTP 400/500、非法 JSON、空响应、超时/TLS/连接错误、错误脱敏、主监控重试/Dead Letter/恢复、Deadman 独立重试/Dead Letter、worker 状态与维护抑制、重复告警去重。

### 4.2 Migration 046 与授权/预算/Worker 测试

```sh
.venv/bin/python -m pytest -q tests/test_mobile_authorization_grants.py
```

结果：**45 passed, 18 warnings in 22.64s**。

覆盖：046 fresh/upgrade/重复迁移与中断恢复、legacy 回填、授权发放/消费/撤销/过期、幂等键与重放、并发单消费、回滚原子性、审计事件、恢复快照/差异审计/tamper 检测、restore safety gate、5 元单次预算、多批次累计语义、单 Worker 实例锁与 lease 恢复。

### 4.3 备份恢复、回滚、Mobile Ops 与预算测试

```sh
.venv/bin/python -m pytest -q \
  tests/test_backup_restore.py \
  tests/test_review_fix_restore.py \
  tests/test_rollback_ops.py \
  tests/test_review_fix_mobile_ops.py \
  tests/test_mobile_budget.py
```

结果：**61 passed, 1 skipped, 19 warnings in 14.43s**。

跳过项为需要 Linux root + 真实 `pocket48` 账户的 root-only 权限测试（本机非 root，按设计跳过）。覆盖：WAL 备份、损坏备份拒绝与目标保护、迁移不兼容拒绝、生产恢复审批/门禁、恢复故障注入与切换保护、046 回滚拒绝且数据库/门禁不变、独立 Worker 识别、单 Worker 锁、未结算预算冻结、5 元上限与 fail-closed。

### 4.4 临时隔离补充验证（不写入仓库、不接触生产）

使用临时目录脚本验证 046 数据备份/恢复闭环：

- `verify_backup(source)`：`integrity=ok`，`migrations=46`，`tables=63`。
- `restore_backup(isolate=True)`：`restored=True`，恢复后 grants `[('grant_accept_1', 'available', 1)]`、events `[('grant_accept_1', 'issued')]`，迁移数 `46`，目标文件权限 `0600`。
- 缺少 046 表的旧备份：`verify_backup` 作为目标迁移子集可读，但 `audit_restore_diff` 返回 `blocking=True`、authorization changed=True（grants/events 均检出 current 新增差异）；生产恢复需灾难恢复授权并落门禁。
- 旧 migrations 目录（不含 046）校验 046 备份：被 `VerifyError` 以 `046_mobile_authorization_grants.sql` 不兼容拒绝。

### 4.5 本地自动化测试、GitHub CI 与生产验收的边界

| 证据层次 | 本次结果 | 说明 |
| --- | --- | --- |
| 本地自动化测试 | 47 passed / 45 passed / 61 passed, 1 skipped；另有临时隔离验证脚本通过 | 上述命令均为本地针对性 pytest/隔离脚本；未修改生产代码，未执行完整 Readiness Drill |
| GitHub CI | PR #20 原提交 `c9a0e12` 的 CI 为成功（文档变更检查，约 10s）；本次修订为 docs-only 提交，CI 仅验证工作流/文档阶段 | **docs-only CI 成功不代表完整代码测试套件通过**；完整代码测试结果以第 4.1-4.3 节本地实际执行命令为准 |
| 生产环境验收 | 本任务未执行生产主机只读核验、生产备份恢复、生产部署或数据库操作 | R-06 生产 Ops Tools 版本待生产核验；生产破坏性恢复失败验证仍为 `PRODUCTION_DESTRUCTIVE_VALIDATION_NOT_PERFORMED` |

## 5. 风险汇总与生产环境影响

| 编号 | 问题/风险 | 等级 | 生产影响 | 建议 |
| --- | --- | --- | --- | --- |
| R-01 | 飞书 11232 频率限制 | 中 | 告警延迟（主监控最多约 15 分钟，Deadman 约 3 分钟），潜在 Dead Letter；无静默成功、无凭据泄漏 | 发送错峰/抖动、11232 延长退避、监控 Dead Letter；避免整点高峰。 |
| R-02 | Deadman 失效后不再重发 FIRING | 高（运维可见性） | 主监控长期故障且 Deadman 3 次失败后，可能无后续告警提醒 | 失败/死信后按间隔重新入队 FIRING，或增加 Dead Letter 重放与告警；补测试。 |
| R-03 | FIRING/RECOVERY 退避期间顺序倒置 | 中 | 可能先收到 RECOVERY 后收到旧 FIRING，增加困惑与消息量 | 恢复时取消同 key 未发 FIRING 或将 RECOVERY 排在其后；补测试。 |
| R-04 | 主监控 recovery 死信无自动重试 | 中 | 恢复通知可能只存在 Dead Letter，不自动补发 | 增加 recovery 重试/人工重放状态。 |
| R-05 | worker `activating` 阶段短暂恢复 | 低/中 | 重启抖动可能产生 RECOVERY→FIRING 反复 | 连续确认或启动宽限期。 |
| R-06 | 生产 Ops Tools 046 兼容性（实际运行版本未确认） | `PENDING_PRODUCTION_VERIFICATION`（条件性高风险） | RELEASE-03 Ops Tools 代码基线 `bb274f4` 含 046 快照/审计/安全门禁实现，但尚无生产实际运行版本、安装文件哈希和实时只读输出证据；若实际仍为旧 `e85d792` 且混用新 migrations，可能绕过 046 授权差异审计 | 执行 3.4 节只读核验命令并留档；确认实际运行版本包含 046 检查、备份恢复兼容后再关闭。 |
| R-07 | 旧 pre-046 备份恢复到 046 生产库 | 中 | 审计阻断、需灾难恢复授权、持久门禁、应用 fail-closed，且有 pre-restore 快照；但经显式灾难恢复仍可能回退 schema/授权数据 | 禁止把 pre-046 备份作为常规回滚；如灾难恢复须在审批计划中先保留 046 数据并明确修复步骤。 |
| R-08 | 多批次授权累计消费超过 5 元 | `CONFIRMED_BY_BUSINESS`（预期行为，非待解决缺陷） | 业务已确认不设跨批次累计上限；每个授权批次单次作业最高 5 元，5 个批次累计 25 元且 `guard_state=ok` 为预期行为；保留现有单次 5 元预算门禁及 fail-closed 保护 | 无需修改预算实现或新增全局累计限制。 |
| R-09 | SQLite 触发器可被具备 DDL 权限的主体移除 | 低（本地完整性） | 应用正常路径不可改终态/删审计；但拥有数据库写权限的主体可移除触发器；`ops_restore` 和测试能检测一致性破坏 | 保持数据库文件与 root/service 权限隔离；恢复前使用新版 `ops_restore.verify_backup` 与审计。 |

## 6. 是否具备进入 G4B 正式授权启用阶段的条件

**结论：有条件具备（Conditional GO），不因本次文档修订提升为 GO；在下列“仍需处理”事项关闭前，不建议直接开放真实付费授权。**

### 已经满足

- Migration 046 授权及审计：授权批次、append-only 审计事件、幂等键/历史记录、旧 legacy 保留与回填、恢复完整性校验均通过。
- 备份恢复兼容性：046 数据在线备份/快照恢复闭环、旧备份审计阻断、旧 migration 目录拒绝、旧应用回滚拒绝且不破坏数据库/门禁均通过。
- 单次 5 元预算门禁：单任务/单批次 5 元上限、预算账本一致性及 fail-closed 保护通过。
- Worker 单实例和单作业保护：独立 worker 识别、单实例锁、lease 恢复、单活跃任务/未结算调用门禁通过。
- 业务预算策略已确认：不设置跨批次累计预算上限，多批次累计超过 5 元为预期行为（`CONFIRMED_BY_BUSINESS`）；不要求新增全局累计预算限制。

### 仍需处理

- R-02：Deadman 进入 Dead Letter 后，主监控持续失联期间不再重发 FIRING（高风险，运维可观测性）。
- R-03：告警恢复发生在 FIRING 重试退避期间时，FIRING 与 RECOVERY 可能出现发送顺序倒置（中风险）。
- R-04：主监控 RECOVERY 进入 Dead Letter 后无自动重试（中风险）。
- R-05：Worker `activating` 阶段可能短暂产生错误恢复（低/中风险）。
- 生产备份与恢复校验：需按批准流程完成生产最新备份及恢复/校验；生产破坏性恢复失败验证继续保留为未执行边界（`PRODUCTION_DESTRUCTIVE_VALIDATION_NOT_PERFORMED`），不得通过破坏性操作关闭。
- 生产 Ops Tools 046 兼容性（R-06）：执行 3.4 节生产只读核验命令，确认实际运行 Release/运维脚本包含 046 授权快照检查、恢复差异审计与 restore safety gate；未取得生产实际运行证据前保持 `PENDING_PRODUCTION_VERIFICATION`，不得将 Git Main HEAD、RELEASE-03 Ops Tools 代码基线 `bb274f4` 与生产实际运行 Release 混为一谈。

## 7. 参考链接

- 飞书开放平台：自定义机器人使用指南（含 11232 限流与 100 次/分钟、5 次/秒说明）  
  https://open.larkoffice.com/document/client-docs/bot-v3/add-custom-bot?lang=zh-CN
- 飞书开放平台：服务端 API 通用错误码  
  https://open.feishu.cn/document/server-docs/api-call-guide/generic-error-code?lang=zh-CN
