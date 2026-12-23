# RELEASE-03 告警可靠性 Outbox 设计与迁移说明

## 1. 目标与范围

本次修复统一解决 R-02（Deadman Dead Letter 后不再重发 FIRING）、R-03（FIRING/RECOVERY 顺序倒置）和 R-04（RECOVERY Dead Letter 无自动重试），并复用主监控与 Deadman 的现有 JSON 状态文件与飞书适配层。

不改动：

- SQLite 数据库 Schema 与业务表/预算/授权数据；
- 飞书配置、Webhook、Token、负责人；
- 业务 API、Worker、G4B 授权与 5 元单次预算门禁；
- 付费功能开关与生产部署环境。

## 2. 统一架构

新增共享模块 `src/pocket48_summarizer/alert_outbox.py`，由 `src/pocket48_summarizer/ops_monitor.py` 与 `scripts/ops_deadman.py` 共同调用：

1. **事件唯一标识与顺序**
   - 每个事件包含 `event_id = <key>:<sequence>:<event>` 与单调递增的 `sequence`。
   - `state["outbox_sequences"]` 持久化每个 key 的最后序号，重启后不会回退。
   - 同一 key 只有最早未处理事件可以发送；较新的 RECOVERY 不会越过未处理的 FIRING；不同 key 的阻塞互不影响。
   - 告警状态回调带 sequence 校验，旧事件延迟返回时不会覆盖新 episode 的当前告警状态。
2. **显式状态机**
   - `pending`：已入队待发送；
   - `sending`：发送前已持久化的在途状态；
   - `retry_wait`：失败后按指数退避等待；
   - `delivered`：飞书确认 `code=0` 后完成并从队列移除（告警记录 `delivery_state`/`recovery_delivery_state` 同步更新）；
   - `dead_letter`：耗尽最大尝试次数，保留完整 payload 与 attempt 信息。
3. **持久化先于网络**
   - 每次发送网络请求前先持久化 `sending` + attempts；
   - 进程被终止/服务重启后，加载时将 `sending` 归并回 `retry_wait`，不会丢失待发送事件；
   - 状态写入失败时不发送网络请求，避免“无法记录但已发送”的不一致。
4. **有限重试与可恢复 Dead Letter**
   - 失败按指数退避（主监控默认 60s 起、上限 900s、最多 5 次；Deadman 默认 60s 起、上限 900s、最多 3 次）。
   - Dead Letter 不被视为送达，保留完整脱敏 payload，状态为 `dead_letter`、`recoverable=true`。
   - 默认冷却 3600s 后自动重新入队（`OPS_ALERT_DEAD_LETTER_RETRY_SECONDS` / `OPS_DEADMAN_DEAD_LETTER_RETRY_SECONDS`），仍受顺序、退避、最大尝试次数保护。
   - 人工安全重投：主监控 `--requeue-dead-letters`、Deadman `--requeue-dead-letters`；只跳过冷却，不绕过顺序/幂等保护。
   - 重复执行人工重投不会重复发送已送达事件；旧事件必须先于同 key 的新事件处理。
5. **未配置 Webhook**
   - 仅记录 `not_configured`，保留 pending 状态，不视为送达；配置补齐后按顺序重试。
6. **Dead Letter 完整保留**
   - 不截断、不静默删除未送达 Dead Letter；保留完整脱敏 payload、`event_id`、`sequence`、`attempts`、`last_error`、`failed_at_ms`/`dead_lettered_ms`。
   - 只有通过冷却自动重投或人工 `--requeue-dead-letters` 重新处理后，事件才离开 Dead Letter；主监控与 Deadman 统一策略。
7. **跨进程互斥**
   - 每个 Outbox 状态文件使用独立锁文件：`<state_file>.lock`（同目录、`0600`，属主与状态文件/状态目录一致；root 手工操作时对齐到服务账户属主）。
   - 使用 Linux/macOS 支持的 `fcntl.flock(LOCK_EX)`，锁覆盖状态读取、修改、网络投递、死信操作和最终持久化；主监控与 Deadman 使用各自状态文件锁，`--requeue-dead-letters` 共享同一把锁。进程退出或崩溃后内核自动释放锁。
8. **投递语义**
   - 系统采用 **At-least-once** 语义，不承诺 Exactly-once；不假设飞书自定义机器人提供服务端幂等能力。
   - 发送前持久化 `sending`。若飞书已成功响应但在持久化 `delivered` 前进程崩溃，恢复后会再次发送同一 `event_id`；消息正文包含 `事件ID：<event_id>`，供人工识别可能的重复通知。事件不会因崩溃丢失。

## 3. 状态迁移与兼容性

- **无 SQLite Migration**：本修复不涉及数据库表结构变更。
- 告警状态 JSON 向后兼容加载：
  - 旧版 `pending_notifications`/`pending` 与 `dead_letters` 字段原样读取；
  - 缺少 `event_id`/`sequence`/`status` 的旧记录按时间顺序补齐并标记 `outbox_version=2`；
  - 旧版仅含摘要、无 payload 的 Dead Letter 保留为历史归档（`recoverable=false`），不会阻塞新事件，也不会被伪造为重投；
  - 新字段在旧版本回滚时会被旧代码忽略，pending 仍包含旧代码所需字段，回滚不会损坏告警状态文件或数据库。

## 4. 配置

默认值向后兼容，生产配置无需强制变化。可选新增：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `OPS_ALERT_DEAD_LETTER_RETRY_SECONDS` | `3600` | 主监控 Dead Letter 自动重新入队冷却（秒） |
| `OPS_DEADMAN_RETRY_MAX_SECONDS` | `900` | Deadman 重试退避上限（秒） |
| `OPS_DEADMAN_DEAD_LETTER_RETRY_SECONDS` | `3600`（可回退使用 `OPS_ALERT_DEAD_LETTER_RETRY_SECONDS`） | Deadman Dead Letter 自动重新入队冷却（秒） |

## 5. 验证与回滚

- 自动化测试：`tests/test_alert_outbox.py`、`tests/test_alert_feishu.py`、`tests/test_ops_monitor.py` 及回滚/Readiness 相关回归。
- 回滚策略：回退到旧 Release/旧 Ops Tools 代码即可（无数据库迁移、无 Schema 变化）；如需回滚代码，先确认 pending 状态可被旧版本读取（字段兼容），不删除告警状态文件；旧版本不会自动恢复 Dead Letter，保留文件供人工排查。
- 不修改生产配置即可保留默认行为；新增冷却/退避配置可按需在 `/etc/pocket48-mobile/ops-monitor.env` 中调整。
