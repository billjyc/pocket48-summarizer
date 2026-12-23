# G4-B 多批次单任务授权升级：实现、审计与生产操作手册

本文件覆盖本次 G4-B 授权续期机制升级的架构审计、数据库迁移、授权生命周期、威胁分析、API 兼容性、自动化测试结果，以及生产升级/回滚和本次**单次 ¥5** 授权操作手册。

> 预算口径：预算上限仅限制**单次任务/单个授权批次**，不超过 ¥5（5,000,000 micros），不是跨批次累计预算上限。历史账本继续独立累计核算支出、预留与未知费用，不清空、不重置。
>
> 本次代码开发未修改生产服务器、生产环境变量或生产数据库，未执行任何真实 AI 调用、OSS 付费任务或生产部署。

## 1. 现有架构审计报告

审计范围：`mobile_g4b_authorization`、`mobile/repository.py`、`mobile/safety_gate.py`、`mobile_jobs`、`mobile_slots`、`mobile_budget`、`mobile_budget_calls`、`/api/mobile/v1/analysis-jobs`、`MobileWorker`、相关测试与运维脚本。

1. **当前 G4B 授权在哪里检查？**
   `MOBILE_SINGLE_JOB_GATE_ENABLED=true` 时，`MobileRepository.create()` 在 `BEGIN IMMEDIATE` 写事务内调用 `_verify_one_job_gate_replay()`（同幂等键重放）或 `_claim_one_job_gate()`（新任务），读取 `mobile_g4b_authorization` 单行表并校验行数、`id=1`、`policy='g4b-one-job-v1'`、状态与字段一致性。API 层 `MobileService.require_analysis()` 还会检查 `restore-safety-gate.json`，且在 `MobileService.__init__` 与 `MobileWorker.claim()` 中再次检查恢复门禁。
2. **授权在哪里消费？**
   `_claim_one_job_gate()` 用条件更新 `UPDATE mobile_g4b_authorization SET state='consumed', job_id=?, owner_id=?, claimed_ms=? WHERE id=1 AND state='available' AND job_id/owner_id/claimed_ms IS NULL` 消费授权；更新与 `mobile_jobs` 插入处于同一事务。
3. **是否存在并发提交导致重复消费的风险？**
   当前实现通过 SQLite `BEGIN IMMEDIATE` 串行化写入，加条件 `UPDATE` 与 `rowcount==1` 校验，并发提交最多一个成功；现有测试 `test_concurrent_create_only_one_succeeds` 验证 `[202, 409]`。新机制继续沿用并加强为同事务条件更新与审计事件。
4. **任务失败后授权是否仍然保持 consumed？**
   是。授权表独立于 Job 生命周期，失败、取消、unknown、完成均不恢复；现有测试 `test_terminal_job_states_do_not_restore_grant` 覆盖。
5. **任务完成后是否允许再次使用旧授权？**
   不允许。旧授权永久保持 `consumed`，删除 Job、修改 job_id、删除幂等键都不会恢复；现有测试覆盖。
6. **如何在不修改历史授权记录的情况下引入新授权？**
   新建 `mobile_authorization_grants` 与追加式 `mobile_authorization_events`（Migration 046），旧表与旧记录原样保留；升级迁移仅将历史已消费的旧记录回填为 generation 1 的只读历史批次，新批次 generation 从 2 起（全新库从 1 起），不会重置旧记录。
7. **授权与预算之间是否存在一致性问题？**
   旧门禁与预算账本相互独立，创建任务时未校验预算账本完整性/未知费用；生产环境通过 `MOBILE_BUDGET_CNY`（硬上限仍为 `<=5.0`）与账本 `limit_micros` 严格一致，`budget._check_integrity` 校验账本与调用明细、`guard_state`、额度与配置一致。多批次创建/发放前额外 fail-closed 校验账本完整性、`guard_state='ok'`、`unknown_micros==0`；单次预算由每个授权批次的 `max_budget_micros <= 5,000,000` 约束，预留/结算按任务维度统计，不再把历史累计支出作为新授权任务的可用额度上限。账本的历史 `spent/reserved/unknown` 继续累计记录且不清零。
8. **如何确保多批次授权仍然遵守单作业限制？**
   每个 grant 唯一 `grant_id`、`generation` 唯一且单调递增；同一时刻最多存在一个未消费且未过期的 `available` 批次（新发放前检查并拒绝重复发放）；消费使用 `WHERE state='available'` 条件更新且通过触发器禁止终态记录被更新或删除；`job_id` 唯一约束保证一个任务只关联一个批次，重放与任务创建均校验批次与 `job_id/owner` 匹配。

### 关键风险结论

- 旧机制仅支持单行一次性消费，无法满足多批次；直接重置或删除旧记录违反审计与不可绕过要求。
- 原预算硬上限 ¥5 保留不变；本次不得将预算上限提升为累计 ¥20，也不得修改生产账本 `limit_micros`。
- 每个多批次授权任务按自身 `max_budget_micros`（≤¥5）作为单次上限预留/结算；历史累计支出仅作为账本核算与审计，不再因历史累计支出提前阻断已授权的新单次任务。
- 旧门禁未检查范围与预算账本健康状态；新机制将这些条件纳入 fail closed。

## 2. 数据库迁移设计（Migration 046）

新增 `src/pocket48_summarizer/migrations/046_mobile_authorization_grants.sql`：

- `mobile_authorization_grants`
  - 主键 `grant_id`；`policy`（`g4b-one-job-v1` 仅用于历史回填 / `g4b-multi-grant-v2` 新发放）；`generation INTEGER NOT NULL UNIQUE CHECK(generation>0)` 单调递增。
  - `state IN ('available','consumed','revoked','expired')`，并用 CHECK 强制各状态字段组合；`expires_ms > created_ms`。
  - `authorization_reference`、`authorized_scope_json`（严格 JSON 范围）、`max_budget_micros`（单次任务预算上限，发放时限制 ≤¥5 且 ≤权威账本 `limit_micros`）、`job_id UNIQUE`、`owner_id`、`created_ms/claimed_ms/consumed_ms/expires_ms`、`created_by`、`revoked_ms/revoked_by/revoke_reason`、`issue_key UNIQUE`、`request_digest`。
  - 触发器：禁止删除；`consumed/revoked/expired` 终态记录禁止任何更新（已消费批次不可能恢复 `available`）。
- `mobile_authorization_events`
  - 追加式审计事件（`issued/consumed/revoked/expired`），记录 `grant_id/event/actor/detail/created_ms`，禁止更新与删除。
- 历史回填：
  - 仅当 `mobile_g4b_authorization` 的 `id=1` 行 `policy='g4b-one-job-v1' AND state='consumed'` 且 grants 为空时，回填为 `grant_id='legacy-g4b-one-job-v1-1'`、`generation=1`、`state='consumed'`，保留原 `job_id/owner_id/claimed_ms`，引用记为 `migration:046:mobile_g4b_authorization#1`，范围记为 `{"analysis":true,"highlight_reanalysis":false,"highlights":true}`，预算上限历史基线 5,000,000 micros，并写入一条 `consumed` 审计事件。
  - 全新数据库迁移时旧表初始为 `available` 且从未授权任务，**不回填**，避免产生免费授权；多批次模式下无有效批次即 fail closed。
  - 旧表 `mobile_g4b_authorization` 不被修改、删除或重置。

### 回滚与兼容

- 数据库层新增表为纯增量迁移，旧版代码不读取新表；回滚应用 Release 前执行 `ops_restore.verify_backup` / 迁移兼容检查。
- `mobile_authorization_grants` / `mobile_authorization_events` 为追加式审计数据，无删除路径；如需在数据库灾难恢复时审计，这些表已加入恢复安全门禁 `requires_reconciliation` 与 `ops_restore` 的备份校验/差异审计。

## 3. 授权生命周期设计

状态机：`available -> consumed`（与任务创建同事务、不可逆）、`available -> revoked`（管理员撤销，不可逆）、`available -> expired`（过期，不可逆；由新批次发放或有效状态判断体现）。

- **发放**：仅通过 `scripts/mobile_authorize.py issue --confirm`。校验操作人、授权依据、范围（`analysis` 必选，`highlight_reanalysis` 需先包含 `highlights`）、`max_budget_micros`（`0 < x <= ¥5` 且 `<=` 权威账本 `limit_micros`）、有效期（`>0` 且 `<=366 天`）、幂等键（重复同键同内容返回原批次，不同内容拒绝）；`restore-safety-gate` 生效、账本异常或 `unknown_micros>0` 一律拒绝；同一时刻仅允许一个可用批次；过期旧批次在发放新批次时转为 `expired` 并写审计事件。
- **消费**：`POST /api/mobile/v1/analysis-jobs` 在 `BEGIN IMMEDIATE` 事务内：幂等重放校验；校验上传/音频；`consume_grant()` 校验迁移就绪、恢复门禁、预算门禁、唯一可用批次、generation 为最新、未过期、请求范围（`options.highlights`）被授权范围覆盖；条件更新为 `consumed` 并写 `consumed` 事件；随后执行队列限制并插入 Job/绑定上传/幂等记录。任一步失败事务整体回滚，授权恢复可用。
- **重放**：相同 `Idempotency-Key` + 同 payload 返回原 Job，并校验 grant 确为同一 Job、owner 一致且 Job 存在；不同 payload 仍为 `409 idempotency_conflict`。
- **撤销**：仅 `available` 且未过期批次可撤销；同操作人同原因重复撤销幂等返回；已消费/已过期/其他撤销请求拒绝。
- **过期**：`expires_ms <= now` 的可用批次拒绝提交（`409 authorization_expired`），状态查询展示 `effective_state='expired'`；新批次发放时持久化 `expired`。
- **范围**：范围 JSON 固定三键布尔值；`highlight_reanalysis` 接口在开启多批次门禁时额外校验任务关联批次范围包含该能力。
- **单次预算**：已关联多批次授权任务的预算预留/结算，按该任务所有 `mobile_budget_calls`（`calling/unknown` 的 reserved 与 `settled` 的 actual）合计对照 `max_budget_micros` 校验，不按历史任务累计 `spent_micros` 扣减；未关联多批次授权的历史任务保持原累计账本行为兼容。
- **查询/审计**：`scripts/mobile_authorize.py status`（只读）输出旧授权行、全部批次、有效状态与全部审计事件。

## 4. 安全威胁分析与 Fail-Closed 设计

| 风险 | 控制 |
| --- | --- |
| 并发提交重复消费 | SQLite `BEGIN IMMEDIATE` + 条件 UPDATE + `rowcount==1`；测试覆盖双并发与回滚 |
| 授权缺失/多个可用/迁移未完成/表结构损坏 | 校验两表存在、列齐全、`schema_migrations` 含 046；否则 `503 authorization_gate_unavailable` |
| 已消费授权复用/篡改 | 终态触发器禁止更新、禁止删除；任务创建只接受 `available`；重放校验 job/owner |
| 范围越权 | 授权范围严格键与布尔类型校验；任务请求 `highlights` 必须被覆盖；重分析能力校验 |
| 过期/撤销 | 过期拒绝 `409 authorization_expired`；撤销拒绝 `409 authorization_revoked` |
| 恢复安全门禁 | API、Worker、发放授权均检查 `restore-safety-gate.json`；门禁存在拒绝新任务与新授权 |
| 预算账本异常/未知费用 | 创建与发放前校验账本一致性、币种、`pricing_version`、额度与配置、`guard_state='ok'`、`unknown_micros==0`；未知费用不会当零费用，且阻止新授权/新任务 |
| 单次超预算 | 沿用 `mobile_budget` 账本与 `mobile_budget_calls` 预留/结算/冻结机制；多批次任务按自身授权 `max_budget_micros <= ¥5` 校验单次任务合计，超限拒绝 `budget_exceeded`；结算超限或实际大于预留触发 `fail_closed`；继承历史任务保留原累计校验 |
| Worker 安全 | 保留独立 Worker、单实例文件锁、`mobile_slots` lease/epoch/恢复、claim/finish 与预算冻结逻辑，未改变 API/Worker 架构或 healthz 语义 |
| 恢复/备份绕过 | 恢复安全门禁持久化在数据库外；`requires_reconciliation` 增加新授权表；`ops_restore` 校验新表一致性并把授权批次变更纳入阻塞差异 |

## 5. 修改文件清单

- 新增 `src/pocket48_summarizer/migrations/046_mobile_authorization_grants.sql`
- 新增 `src/pocket48_summarizer/mobile/authorization.py`
- 新增 `scripts/mobile_authorize.py`
- 新增 `tests/test_mobile_authorization_grants.py`
- 新增 `docs/management/g4b-multi-batch-authorization/IMPLEMENTATION-AND-OPERATIONS.md`
- 修改 `src/pocket48_summarizer/mobile/repository.py`（策略路由、消费/重放/范围校验）
- 修改 `src/pocket48_summarizer/mobile/budget.py`（提交前 fail-closed 账本门禁、多批次单次任务预算上限预留/结算）
- 修改 `src/pocket48_summarizer/mobile/api.py`（注入 settings、重分析范围校验）
- 修改 `src/pocket48_summarizer/mobile/safety_gate.py`（对账清单增加新授权表）
- 修改 `src/pocket48_summarizer/config.py`（保持 `MOBILE_BUDGET_CNY` ¥5 硬上限、新增 `MOBILE_AUTHORIZATION_POLICY`）
- 修改 `scripts/ops_restore.py`（新授权表备份校验与差异审计、阻塞判定）
- 修改 `deploy/README.md`、`deploy/mobile-integration.env.example`、`.github/workflows/ci.yml`、`.github/ci/smoke-tests.txt`
- 修改迁移相关既有测试断言（迁移总数 45→46）：`tests/test_db.py`、`tests/test_test_isolation.py`、`tests/test_mobile_worker_cli.py`、`tests/test_rollback_ops.py`、`tests/test_backup_restore.py`

## 6. 自动化测试结果

测试不发起任何真实外部付费调用（使用 Fake Store / Fake Adapter）。

执行命令：

```sh
.venv/bin/python -m pytest -q -p no:warnings \
  tests/test_mobile_authorization_grants.py \
  tests/test_mobile_one_job_gate.py \
  tests/test_mobile_budget.py \
  tests/test_db.py \
  tests/test_test_isolation.py \
  tests/test_mobile.py \
  tests/test_mobile_integration_profile.py \
  tests/test_mobile_preflight_wal.py \
  tests/test_review_fix_mobile_ops.py \
  tests/test_mobile_worker_cli.py \
  tests/test_review_fix_restore.py \
  tests/test_rollback_ops.py \
  tests/test_backup_restore.py \
  tests/test_paid_call_safety.py
```

结果：**281 passed, 1 skipped**（跳过项为需要 root 与真实 `pocket48` 系统账号的隔离恢复演练用例）。其中新增 `tests/test_mobile_authorization_grants.py` 为 **26 passed**，覆盖单次 ¥5 预算上限、历史累计支出不阻断已授权单次任务、超单次上限拒绝、账本异常/未知费用 fail closed。

覆盖矩阵：

- 授权生命周期：全新库无免费批次、历史 consumed 回填且旧行原样保留、新授权创建/消费、已消费拒绝再次使用、过期拒绝、范围不匹配拒绝、撤销、历史授权保留、多批次独立与 generation 递增、重分析范围校验。
- 并发与幂等：两个并发请求争抢一个授权、相同请求重放、授权消费后 Job 插入失败回滚、数据库触发器中断回滚、迁移未完成/授权表缺失 fail closed。
- 预算：单次授权上限 ≤¥5、历史支出 69,455 micros 不被清零、账本额度不匹配 fail closed、`guard_state` 异常拒绝、未知费用冻结拒绝；单次任务预算上限生效且不被历史累计支出阻断；超单次上限 `budget_exceeded`；结算超限 fail closed。
- Worker：正常完成、失败、unknown、取消后授权保持 `consumed`；API/Worker 重启保持；单 Worker 实例锁；lease 过期重新 claim；历史既有预算预留/结算/冻结回归测试。
- 安全恢复：恢复安全门禁文件阻止提交与发放；授权记录损坏拒绝；迁移未完成拒绝；`ops_restore.verify_backup` 校验新授权表；`requires_reconciliation` 与差异审计覆盖新表。

## 7. 预算核算验证

生产账本口径：`1 CNY = 1,000,000 micros`。

- 当前生产：`currency=CNY`、`limit_micros=5,000,000`、`spent_micros=69,455`、`reserved_micros=0`、`unknown_micros=0`、`guard_state=ok`。
- 本次目标：**不修改生产账本 `limit_micros` 及任何累计字段**，保持 ¥5；`MOBILE_BUDGET_CNY` 保持 5。
- 新授权批次 `max_budget_micros=5,000,000`（≤¥5），作为**单次任务预算上限**；任务调用预留/结算只累计该任务自身的 `mobile_budget_calls` 与授权上限比较，不受历史任务累计 `spent_micros=69,455` 扣减影响。
- 历史支出、预占、未知费用仍独立累计并做账本完整性校验，禁止通过重建或清空账本重置预算。
- 测试已验证：历史支出保留；单次任务在账本累计已接近/超过 `limit_micros` 时仍可按自身授权上限预留/结算；单次超授权上限被拒绝；`limit_micros` 与配置不一致、`guard_state` 异常、`unknown_micros>0` 时 fail closed。

## 8. API 兼容性分析

- 默认 `MOBILE_AUTHORIZATION_POLICY=g4b-one-job-v1` 时，旧版接口行为、错误码、旧表校验与测试保持完全兼容。
- 启用 `g4b-multi-grant-v2` 后，`POST /api/mobile/v1/analysis-jobs` 的请求/响应 schema 不变，仅权限门禁与预算上限口径切换；旧授权表仍原样存在。
- 新增错误码：`authorization_scope_mismatch` (403)、`authorization_expired`/`authorization_revoked`/`one_job_limit_reached` (409)、`budget_unknown_present`/`budget_guard_unavailable`/`restore_safety_gate`/`authorization_gate_unavailable` (503)；既有 `idempotency_conflict`、`unsupported_feature` 等保持不变。
- `GET /capabilities`、状态查询、结果查询 schema 未变；高光重分析额外校验任务关联 grant 范围。
- 无新增无认证重置接口；管理员操作仅通过主机侧 CLI。

## 9. 生产升级及回滚方案

### 升级（需代码审查合并后由有权限操作者执行，本轮未执行）

1. 确认 `restore-safety-gate.json` 不存在；确认生产库 `quick_check=ok`、无活动 job/lease/未决付费调用；记录当前 Release、账本与 `mobile_g4b_authorization` 快照。
2. 按现有发布流程部署包含本次改动的 Release（此时保持历史环境变量与 `MOBILE_AUTHORIZATION_POLICY=g4b-one-job-v1`，付费门禁仍关闭）。启动后 Migration 046 自动应用，历史 consumed 行回填为 generation 1 历史批次，旧表不被修改。
3. 使用 `scripts/mobile_authorize.py --env-file /etc/pocket48-mobile/app.env status` 只读核验：`migration_applied=true`，旧行 `state=consumed` 且 `job_id` 不变，`grants` 含 `legacy-g4b-one-job-v1-1`（consumed），无新可用批次。
4. **不要修改** `mobile_budget.limit_micros`（保持 `5,000,000` 与 `spent_micros=69,455`、`reserved_micros=0`、`unknown_micros=0`）以及 `MOBILE_BUDGET_CNY=5`。
5. 更新 `/etc/pocket48-mobile/app.env`（仅以下项；保留密钥与其他配置不变）：
   ```env
   MOBILE_BUDGET_CNY=5
   MOBILE_AUTHORIZATION_POLICY=g4b-multi-grant-v2
   MOBILE_ANALYSIS_ENABLED=true
   MOBILE_HIGHLIGHTS_ENABLED=true
   MOBILE_HIGHLIGHT_REANALYSIS_ENABLED=false
   MOBILE_SINGLE_JOB_GATE_ENABLED=true
   ```
6. 启动 API 与 Worker，核验 `/healthz`、`worker_enabled=false`、独立 Worker 心跳/ready；再运行 `mobile_authorize.py status` 与只读账本检查。注意：`mobile_prod_preflight.py` 的付费门禁基线检查会因本次已授权开启 `MOBILE_ANALYSIS_ENABLED/MOBILE_HIGHLIGHTS_ENABLED` 而报告 `paid_gate_enabled:*`（这是该脚本面向关闭基线的预期结果）；本次授权窗口内以 `/healthz`、服务状态、Worker 心跳、账本核验与授权 `status` 作为放行证据，窗口结束必须恢复关闭。
7. 发放本次授权批次（先 dry-run 再 `--confirm`，见第 10 节）。

### 回滚

- 未发生新的付费调用前：停止 API/Worker；调用 CLI 撤销未消费批次（或直接切换回 legacy 策略，旧表仍为 consumed，fail closed）；恢复旧环境变量与旧 Release（无需修改预算额度）。
- 已发生新付费调用/结算后：不得清空或重置账本；若新 Release 已部署，优先保持新 Release、关闭 `MOBILE_ANALYSIS_ENABLED`/`MOBILE_HIGHLIGHTS_ENABLED`、撤销未消费批次并停止 Worker，等待对账后再决定是否回滚；旧 Release 的预算上限同为 ¥5，但仍需确认账本 `guard_state='ok'` 且无未知费用。
- 已触发 `restore-safety-gate.json` 时：保持付费功能关闭，按既有 Runbook 完成外部对账后显式移除门禁；新授权表与事件已纳入对账清单与恢复差异审计。

## 10. 本次单次 ¥5 授权生产配置操作手册（未执行）

授权范围：`AI_ANALYSIS=ENABLED`、`AI_HIGHLIGHTS=ENABLED`、`HIGHLIGHT_REANALYSIS=DISABLED`、`MOBILE_SINGLE_JOB_GATE_ENABLED=true`、**单次任务预算上限 ¥5（`max_budget_micros=5,000,000`，非累计 ¥20）**、保留恢复安全门禁、不允许超预算调用。

在完成第 9 节步骤 1–6 后，由授权操作者在生产主机执行（引用、操作人、幂等键必须使用真实审批记录，不得留空）：

```sh
# 1) dry-run（不写库）
python scripts/mobile_authorize.py --env-file /etc/pocket48-mobile/app.env issue \
  --scope analysis,highlights \
  --max-budget-cny 5 \
  --authorization-reference "<本次书面授权/变更审批号>" \
  --operator "<操作人>" \
  --expires-in-hours 24 \
  --idempotency-key "<唯一幂等键>"

# 2) 确认发放（输出 grant_id/generation=2/expires_ms/created=true 并留存审计）
python scripts/mobile_authorize.py --env-file /etc/pocket48-mobile/app.env issue \
  --scope analysis,highlights \
  --max-budget-cny 5 \
  --authorization-reference "<本次书面授权/变更审批号>" \
  --operator "<操作人>" \
  --expires-in-hours 24 \
  --idempotency-key "<唯一幂等键>" --confirm

# 3) 只读核验状态
python scripts/mobile_authorize.py --env-file /etc/pocket48-mobile/app.env status
```

验收要点：

- 旧表 `mobile_g4b_authorization` 仍为 `policy=g4b-one-job-v1`、`state=consumed`、`count=1` 原记录，未被重置。
- `mobile_authorization_grants` 存在 generation 1（历史 consumed）与 generation 2（本次 available，范围 `analysis+highlights`，`highlight_reanalysis=false`，`max_budget_micros=5000000`，绑定授权依据/操作人/有效期）。
- 账本保持 `limit_micros=5000000`、`spent_micros=69455`、`reserved_micros=0`、`unknown_micros=0`、`guard_state=ok`，`MOBILE_BUDGET_CNY=5`。
- 每个批次最多成功创建一个 AI 分析任务，单次任务预算上限 ¥5；任务创建后该批次保持 `consumed`，失败/完成/取消/unknown 均不恢复；第二次提交（同或不同幂等键）被拒绝。
- 若出现 `unknown_micros>0` 或 `guard_state!=ok`：立即停止新授权与新任务提交，完成对账前不得发放新批次。
- 窗口结束后：关闭 `MOBILE_ANALYSIS_ENABLED`/`MOBILE_HIGHLIGHTS_ENABLED`（保持 `MOBILE_HIGHLIGHT_REANALYSIS_ENABLED=false`、`MOBILE_SINGLE_JOB_GATE_ENABLED=true`），撤销未消费批次并执行只读核验。
