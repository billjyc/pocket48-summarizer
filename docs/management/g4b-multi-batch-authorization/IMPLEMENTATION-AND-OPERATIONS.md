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

- **发放（FIX-01/FIX-05/P2-01）**：仅通过 `scripts/mobile_authorize.py issue --confirm` 或核心 `issue_grant()`。校验顺序：请求参数 → 恢复安全门禁（含合法幂等重放优先阻断）→ `BEGIN IMMEDIATE` → 迁移/结构检查 → 已有幂等键检查与合法重放/冲突判定 → **新授权策略检查（仅 `g4b-multi-grant-v2` 允许创建；v1 或其他策略拒绝 `policy_mismatch`）** → 预算与并发安全检查 → 创建授权与审计事件 → 原子提交。校验操作人、授权依据、范围（`analysis` 必选，`highlight_reanalysis` 需先包含 `highlights`）、`max_budget_micros`（`0 < x <= ¥5` 且 `<=` 权威账本 `limit_micros`）、有效期（`>0` 且 `<=366 天`）、幂等键（同幂等键 + 相同请求参数含 `validity_ms` 返回原批次且不延长有效期；不同范围/预算/依据/有效期均明确冲突）；`restore-safety-gate` 生效、账本异常或 `unknown_micros>0` 一律拒绝；同一时刻仅允许一个可用批次；存在未完成任务、有效 Worker lease、未释放预算预占或 `calling` 调用时禁止发放新批次；过期旧批次在发放新批次时转为 `expired` 并写审计事件。CLI dry-run 对同幂等键同参数明确返回 `replay=true`、`would_create=false`、`existing_grant_id`，不因已有可用授权、活跃任务或策略切换产生误导性阻塞；不同参数明确 `issue_key_conflict`；新授权发放的全部门禁保持不变。
- **消费（FIX-01）**：`POST /api/mobile/v1/analysis-jobs` 在 `BEGIN IMMEDIATE` 事务内：幂等重放校验（保留已消费历史任务的幂等重放）；校验上传/音频；`consume_grant()` 校验迁移就绪、恢复门禁、预算门禁、不存在未完成任务/Worker lease/未结算付费调用、唯一可用批次、generation 为最新、未过期、请求范围（`options.highlights`）被授权范围覆盖；条件更新为 `consumed` 并写 `consumed` 事件；随后执行队列限制并插入 Job/绑定上传/幂等记录。任一步失败事务整体回滚，授权恢复可用。
- **重放（FIX-01/FIX-06）**：相同 `Idempotency-Key` + 同 payload 返回原 Job，并校验 grant 确为同一 Job、owner 一致且 Job 存在；v1 历史任务/迁移后消费任务均可重放；不同 payload 仍为 `409 idempotency_conflict`。
- **撤销**：仅 `available` 且未过期批次可撤销；同操作人同原因重复撤销幂等返回；已消费/已过期/其他撤销请求拒绝。
- **过期**：`expires_ms <= now` 的可用批次拒绝提交（`409 authorization_expired`），状态查询展示 `effective_state='expired'`；新批次发放时持久化 `expired`。已合法消费授权的下发有效期只约束领取，不因任务执行时间较长而拒绝 Worker 恢复或续跑。
- **范围**：范围 JSON 固定三键布尔值；`highlight_reanalysis` 接口在开启多批次门禁时额外校验任务关联批次范围包含该能力；Worker 按阶段复核范围（`highlighting` 需 `highlights`，重分析需 `highlight_reanalysis`）。
- **单次预算（FIX-02）**：所有付费路径（ASR/LLM 摘要/高光/失败重试/Worker 恢复）通过 `budget.reserve` / `budget.settle_key` 的统一预算门禁。多批次任务按该任务所有 `mobile_budget_calls`（`calling`/`unknown` 的 reserved 与 `settled` 的 actual）合计对照授权 `max_budget_micros <= ¥5` 校验，创建新调用、不同 call_key、重试、Worker 重启均不重置额度；供应商实际结算金额如实记录，超过预留或导致任务合计超限会置 `guard_state='fail_closed'`；历史 v1 任务仅在明确匹配旧授权记录时走兼容路径，异常 v2 任务缺失/损坏授权时 fail closed，不静默退回旧的累计预算路径。
- **Worker 复核（FIX-02）**：Worker claim（含 lease 过期重领）、真实付费调用前、失败重试与重启恢复均在事务/执行边界校验任务关联授权存在、合法消费、job/owner 一致、策略与预算合法（≤¥5）、范围允许当前阶段、恢复安全门禁未生效、迁移完整；缺失或异常直接拒绝付费调用。
- **CLI 预检（FIX-05）**：dry-run 使用只读 SQLite 连接检查数据库可访问性、迁移状态、授权策略、恢复安全门禁、未完成任务、可用授权、未结算调用、未知费用、授权范围与单次 ¥5 上限、预算账本完整性，不写授权/账本/事件；正式执行在写事务内重新校验。
- **迁移兼容（FIX-06）**：v1 consumed 升级回填为 generation 1；v1 available 迁移后不产生免费 v2 授权，继续由 v1 合法消费时写入对应 v1 grant；v1→v2 切换后历史任务重放/新批次发放保持可追溯；迁移脚本可重复执行且中断回滚后可安全重试。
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
| 未完成任务/lease 期间发放或创建第二任务 | 发放与消费均在 `BEGIN IMMEDIATE` 事务内检查活跃任务、`mobile_slots`/lease、未结算 `calling` 调用与预算预占；拒绝 `active_job_in_progress`/`budget_calls_unsettled`/`one_job_limit_reached` |
| Worker 静默降级 | 多批次任务在 Worker claim、真实付费前最终检查及所有预算路径强制校验授权；无授权或异常不退回旧累计路径，异常拒绝付费；仅显式匹配历史 v1 记录允许兼容 |
| Worker 安全 | 保留独立 Worker、单实例文件锁、`mobile_slots` lease/epoch/恢复、claim/finish 与预算冻结逻辑，未改变 API/Worker 架构或 healthz 语义 |
| 恢复/备份绕过 | 恢复安全门禁持久化在数据库外；`requires_reconciliation` 增加新授权表；`ops_restore` 校验新表全部关键字段、consumed 与 job/owner/用户一致性、审计事件完整性，并在差异审计中覆盖授权批次新增/删除/状态/关键字段变化与事件变化 |

## 5. 修改文件清单

- 新增 `src/pocket48_summarizer/migrations/046_mobile_authorization_grants.sql`
- 新增 `src/pocket48_summarizer/mobile/authorization.py`
- 新增 `scripts/mobile_authorize.py`
- 新增 `tests/test_mobile_authorization_grants.py`
- 新增 `docs/management/g4b-multi-batch-authorization/IMPLEMENTATION-AND-OPERATIONS.md`
- 修改 `src/pocket48_summarizer/mobile/repository.py`（策略路由、消费/重放/范围校验、v1 消费写入 grant）
- 修改 `src/pocket48_summarizer/mobile/worker.py`（claim/恢复/真实付费前授权复核与 fail closed）
- 修改 `src/pocket48_summarizer/mobile/budget.py`（提交前 fail-closed 账本门禁、多批次单次任务预算上限预留/结算统一门禁、v2 无授权 fail closed）
- 修改 `src/pocket48_summarizer/mobile/analysis.py`、`summary.py`、`highlights/scan.py`（结算路径传入 settings 以执行统一授权预算校验）
- 修改 `src/pocket48_summarizer/mobile/api.py`（注入 settings、重分析范围校验）
- 修改 `src/pocket48_summarizer/mobile/safety_gate.py`（对账清单增加新授权表）
- 修改 `src/pocket48_summarizer/config.py`（保持 `MOBILE_BUDGET_CNY` ¥5 硬上限、新增授权策略常量）
- 修改 `scripts/ops_restore.py`（新授权表全字段/审计事件备份校验、差异审计与阻塞判定）
- 修改 `scripts/rollback_mobile_release.py`（Migration 046 不可回退提示与故障隔离指引）
- 修改 `src/pocket48_summarizer/ops_monitor.py`（多批次策略下不把累计费用与单任务额度比值误报为累计预算告警）
- 修改 `scripts/mobile_authorize.py`（只读预检 dry-run、稳定幂等有效期语义）
- 修改 `src/pocket48_summarizer/mobile/authorization.py`（P2-01：`issue_grant()` 写事务内策略校验顺序与幂等重放一致；preflight 新授权/重放/冲突阻塞语义对齐）
- 修改 `deploy/README.md`、`deploy/mobile-integration.env.example`、`.github/workflows/ci.yml`、`.github/ci/smoke-tests.txt`、`.github/ci/g4b-authorization-tests.txt`
- 修改迁移相关既有测试断言（迁移总数 45→46）：`tests/test_db.py`、`tests/test_test_isolation.py`、`tests/test_mobile_worker_cli.py`、`tests/test_rollback_ops.py`、`tests/test_backup_restore.py`
- 修改/新增回归测试：`tests/test_mobile_authorization_grants.py`、`tests/test_review_fix_mobile_ops.py`

## 6. 自动化测试结果

测试不发起任何真实外部付费调用（使用 Fake Store / Fake Adapter）。

执行命令（与 GitHub Actions 的 G4-B 回归步骤一致，文件清单见 `.github/ci/g4b-authorization-tests.txt`）：

```sh
bash -c 'mapfile -t tests < <(grep -v "^[[:space:]]*#" .github/ci/g4b-authorization-tests.txt | sed "/^[[:space:]]*$/d"); .venv/bin/python -m pytest -q "${tests[@]}"'
```

本地全量回归（`pytest -q`）：**974 passed, 10 skipped**（约 3 分钟；跳过项为需要 root/系统账号的既有用例）。其中 `tests/test_mobile_authorization_grants.py` 为 **45 passed**，覆盖 FIX-01～FIX-06 与 P2-01 全部新增场景：并发发放/创建、活跃任务与 lease 阻塞、未结算阻塞后结算续期、单任务累计 5 元、并发预留、重试/重启不重置、累计超 ¥5/¥20 仍可运行、Worker 授权缺失/篡改/越权/迁移缺失、授权过期后长期执行、正式发放与 dry-run 策略一致性（v1 拒绝 policy_mismatch、v2 创建成功、策略切换合法重放、恢复门禁优先阻断重放、拒绝前后无副作用）、CLI 只读预检与幂等重放/冲突、迁移重复/中断恢复、v1 available→v2 切换、恢复审计字段/事件/账本差异与 pre-046 回滚拒绝。

GitHub Actions 实测（PR #19）：

- PR 代码提交 SHA：`545bba898ea7f24f30f7fb4aaef3a49e75508399`
- GitHub Actions checkout 合并 SHA（日志 `g4b_commit_sha`）：`12b6ec16a2af1ba0c59b9d2095e26c4e0216f4ec`
- Run ID：`51271779448`，链接：https://github.com/billjyc/pocket48-summarizer/actions/runs/51271779448
- CI job：Test and validate，结论 success，耗时 3m30s
- 实际命令：`python -m pytest -q -ra tests/test_mobile_authorization_grants.py ... tests/test_ops_monitor.py`（18 个文件，见 `.github/ci/g4b-authorization-tests.txt`）
- G4-B 回归步骤：**347 passed, 1 skipped, 2 warnings in 115.96s**
- Smoke 步骤：**45 passed, 1 warning in 17.12s**
- 未覆盖范围：PR 默认不跑全仓测试（全仓测试仅在 tag 或 workflow_dispatch full 时运行）；本地全量 971 passed/10 skipped；真实付费/生产凭据与 root 隔离演练未执行（按边界禁止）。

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

### 回滚与故障恢复（FIX-04）

- **前向恢复策略**：生产升级手册统一采用 **Migration 046 兼容的前向恢复策略**：不删除 Migration 046 迁移记录，不删除授权表或审计事件，不清空或重建历史费用账本；故障时通过关闭付费、撤销未消费批次、保持 046 兼容 Release 或部署前向修复 Release 恢复。
- **不可回退到 pre-046 Release**：当前生产 Release `e41617bbb94b277c51d46e14433be738d9025600` 不含 Migration 046。应用迁移 046 后，`rollback_mobile_release.py` 会因数据库存在目标 Release 不认识的迁移而拒绝回滚（错误信息明确提示 Migration 046 不可回退）；这是正确保护，禁止删除 `schema_migrations` 046 记录、删除授权表/事件或关闭迁移兼容检查。
- **安全降级/故障隔离（首选）**：保持包含 Migration 046 的当前或前向修复 Release 运行，停止付费调用：关闭 `MOBILE_ANALYSIS_ENABLED=false`、`MOBILE_HIGHLIGHTS_ENABLED=false`（`MOBILE_HIGHLIGHT_REANALYSIS_ENABLED=false`），停止或排空 Worker；通过 `scripts/mobile_authorize.py revoke --confirm` 撤销未消费批次；保留数据库、授权表、审计事件与历史账本不动。该路径已在隔离测试中验证回滚脚本拒绝后数据库哈希、门禁文件、账本与迁移记录均不变。
- **前向恢复**：修复问题后部署新的 046-compatible Release；如外部付费状态未知或已触发 `restore-safety-gate.json`，必须保持付费关闭并按既有 Runbook 完成对账后显式移除门禁，禁止自动清除、禁止用旧备份覆盖并忽略已发生费用。
- **仅当存在 046-compatible 旧版本时**才可应用回滚；当前没有该 Release 时明确不能安全回退至原 Release。
- **Ops Tools 兼容性**：`backup_sqlite` 为整库在线备份，无需结构变更；`ops_restore` 已升级以校验/审计新授权表，恢复含 046 的数据库前应使用升级后的 Ops Tools Release；`rollback_mobile_release` 保持严格迁移兼容检查并增加 046 指引；`ops_monitor` 在 `g4b-multi-grant-v2` 下不再以累计 `spent/limit` 触发单任务额度告警；`mobile_preflight`/`ops_preflight` 现有活跃任务与预算检查仍适用，无需重做 RELEASE-03 运维建设。

## 10. 本次单次 ¥5 授权生产配置操作手册（未执行）

授权范围：`AI_ANALYSIS=ENABLED`、`AI_HIGHLIGHTS=ENABLED`、`HIGHLIGHT_REANALYSIS=DISABLED`、`MOBILE_SINGLE_JOB_GATE_ENABLED=true`、**单次任务预算上限 ¥5（`max_budget_micros=5,000,000`，非累计 ¥20）**、保留恢复安全门禁、不允许超预算调用。

在完成第 9 节步骤 1–6 后，由授权操作者在生产主机执行（引用、操作人、幂等键必须使用真实审批记录，不得留空）：

```sh
# 1) 只读预检 dry-run（不写库；检查迁移/策略/安全门禁/活跃任务/可用授权/未结算调用/未知费用/预算/范围）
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

## 11. PR #19 集中整改及验收矩阵

| 整改编号 | 原问题 | 修复方案 | 修改文件 | 测试证据 | 结论 |
| --- | --- | --- | --- | --- | --- |
| FIX-01 | 单作业门禁只限制同时 available 数量，活跃任务/lease/未结算调用期间仍可能发放批次或创建第二任务 | `issue_grant`/`consume_grant` 在 `BEGIN IMMEDIATE` 事务内统一检查活跃 job、slot/lease、`calling` 调用与 `reserved_micros`；未完成或未结算时拒绝；终态并结算后允许下一批次；保留幂等重放 | `mobile/authorization.py`、`mobile/repository.py`、`tests/test_mobile_authorization_grants.py` | 并发发放、活跃任务/lease 阻塞、未结算阻塞后结算续期、并发创建、幂等重放测试 | 已关闭 |
| FIX-02 | Worker 与部分预算路径可能在授权缺失/异常时退回旧逻辑 | Worker claim/lease 重领/真实付费前校验授权存在、已消费、job/owner/策略/范围/预算合法且≤¥5、恢复门禁；预算 `reserve`/`settle_key` 统一按单任务授权 cap 汇总 settled/reserved/unknown，v2 无授权/异常 fail closed，不静默降级；历史 v1 仅显式匹配兼容；实际费用超预留/超限如实入账并 fail_closed | `mobile/worker.py`、`mobile/budget.py`、`mobile/authorization.py`、`mobile/analysis.py`、`mobile/summary.py`、`mobile/highlights/scan.py` | Worker 缺失/篡改/越权/迁移缺失拒绝、消费授权过期后长期执行、单任务累计 5 元、并发预留、重试/重启不重置、累计超 5/20 元仍正常、历史账本保留 | 已关闭 |
| FIX-03 | 恢复校验/差异审计未完整覆盖授权字段与审计事件 | `verify_backup` 校验全部 grant 字段、generation 连续性、范围、consumed 与 job/owner/用户一致性、事件完整性与状态事件；差异审计覆盖 grant 全字段、新增/删除/状态/字段变化与事件新增/删除/变化并阻塞恢复；保持人工恢复安全门禁 | `scripts/ops_restore.py`、`mobile/safety_gate.py`、`tests/test_mobile_authorization_grants.py` | 授权篡改、事件缺失、owner 不一致、历史备份授权状态回退、费用账本差异均为阻塞并校验失败 | 已关闭 |
| FIX-04 | Rollback 工具会拒绝含 046 的数据库回滚到旧版本，缺少明确生产方案 | 保持严格迁移兼容检查并给出 Migration 046 不可回退提示；文档明确不能安全回退到 pre-046 Release，提供付费关闭/撤销批次/隔离数据库/前向修复与恢复门禁方案；隔离测试验证拒绝后 DB/门禁/账本/迁移记录不变；评估并同步 ops_restore/ops_monitor/rollback/备份预检 | `scripts/rollback_mobile_release.py`、`src/pocket48_summarizer/ops_monitor.py`、本文档 | `tests/test_review_fix_mobile_ops.py` 中 pre-046 回滚拒绝与状态保留测试；升级迁移测试 | 已关闭 |
| FIX-05 | dry-run 非真正预检；幂等摘要未包含有效期且动态时间易误冲突 | `preflight_issue` 只读检查数据库/迁移/策略/恢复门禁/活跃任务/可用授权/未结算调用/未知费用/范围/预算上限/账本并返回 blocking；正式执行写事务内重校验；幂等摘要包含稳定 `validity_ms`，同键同参数返回原授权且不延长有效期，不同有效期/范围/预算/依据明确冲突 | `scripts/mobile_authorize.py`、`mobile/authorization.py`、`tests/test_mobile_authorization_grants.py` | CLI 只读预检无副作用、恢复门禁/策略/范围阻塞、可用授权/活跃任务阻断、幂等同键与各字段冲突测试 | 已关闭 |
| FIX-06 | v1 available 迁移后消费及切换 v2 可能缺少 grant；迁移重复/中断恢复未验证 | v1 消费时写入对应 v1 grant 与事件；统一重放/Worker/预算对 v1 grant 兼容；迁移回填按 job_id 幂等并分配下一 generation；保持 consumed 历史不被重激活；增加重复执行与中断回滚重试测试 | `migrations/046_mobile_authorization_grants.sql`、`mobile/authorization.py`、`mobile/repository.py`、`tests/test_mobile_authorization_grants.py` | v1 available 迁移→v1 消费→v2 切换/重放/新批次测试；consumed 升级保留；迁移重复执行与中断回滚测试 | 已关闭 |

集中验收结论：

- P0-01（累计 ¥20 预算硬门禁）按负责人口径撤销，系统不设全局累计预算上限；保留 `MAX_MOBILE_BUDGET_CNY=5.0` 与单任务 ¥5 上限。
- 所有 P1（FIX-01～FIX-04）已关闭；P2（FIX-05、FIX-06）已在本轮解决；最终 P2-01（`issue_grant()` 写事务内补齐 `g4b-multi-grant-v2` 策略校验，拒绝 v1/异常策略发放新授权同时保留已有合法幂等重放）已关闭。
- PR #19 的 GitHub Actions 实际测试结果、commit SHA、Run ID 与日志链接以 PR 页面和最终验收报告为准（不将本地结果冒充 CI 实测结果）。
- 尚未解决风险：当前不存在包含 Migration 046 的旧应用 Release，因此迁移后无法版本回退到生产基线 `e41617...`，只能通过付费关闭/撤销批次/前向修复隔离恢复；`mobile_prod_preflight.py` 的付费门禁关闭基线检查在授权窗口内会按设计报告 `paid_gate_enabled:*`。
- 建议：在 GitHub Actions 完整相关回归与独立代码复审通过后合并；不自动合并、不自动部署、不自动发放生产授权。

## 12. AI-04-FIX-02：Legacy 与 Grant 重新分析能力边界（2026-12-24）

- **能力边界**：`g4b-one-job-v1` 仅覆盖 `analysis` 与 `highlights`，永不包含 `highlight_reanalysis`；`g4b-multi-grant-v2` 由每个已消费批次 `authorized_scope_json` 决定，只有包含 `highlight_reanalysis` 才允许高光重分析。
- **能力宣告**：`GET /api/mobile/v1/capabilities` 在 `MOBILE_SINGLE_JOB_GATE_ENABLED=true` 且策略为 Legacy 时不再返回 `highlight_reanalysis` / `highlight_review_budget`；Grant v2 仍按服务开关宣告。旧客户端或未知能力按未开放处理。
- **API 前置拒绝**：`POST /api/mobile/v1/analysis-jobs/{id}/highlight-runs` 在入队前依次校验服务可用/安全门禁、任务归属、策略、已消费授权范围与任务条件；Legacy 或范围不足返回 `403 authorization_scope_mismatch`，不写 `mobile_highlight_actions`/`mobile_highlight_runs`、不路由为 queued、不产生预算或供应商调用；即使残留授权行被改写为更宽 scope，Legacy 策略仍强制拒绝。
- **Worker 终态**：`mobile/worker.py` 将授权拒绝分两类处理。永久性错误（`authorization_scope_mismatch`、`authorization_expired`、`authorization_revoked`）在 claim 阶段即写入明确失败终态（有已发布结果为 `partial_failed`，否则 `failed`）、安全错误码/消息、`retryable=false`，释放 lease 与 `mobile_slots`，保留既有 `result_version`/`mobile_results`、预算账本与审核数据；临时门禁/存储错误（`restore_safety_gate`、`authorization_gate_unavailable`）不终结任务，回退为 queued 并等待恢复，不执行供应商调用。
- **历史异常任务**：不需要数据库迁移或批量改写历史数据。Worker 下次领取到历史 queued 的不可执行任务时按上述规则逐条终结；不删除历史任务、不改写 AI 结果、不篡改费用账本、不触发供应商调用。详见 `docs/ai-04-fix-02/README.md`。
