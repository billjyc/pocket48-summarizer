# AI-04-FIX-02：Legacy 授权重新分析状态机修复（Backend）

- 分支：`feat/ai-04-cloud-analysis-persistence`（追加到原 Backend PR #24）
- 日期：2026-12-24
- 范围：Legacy / Grant 重新分析授权边界、API 入队前校验、Worker 永久/临时错误分类与终态、历史异常任务处理方案、by-live 一致性、回归测试与联合 E2E。
- 未执行：生产服务器 / 生产数据库迁移 / 生产环境变量变更 / 真实付费 ASR/LLM/OSS 调用 / 自动部署 / 自动合并。

## 1. 授权策略审计报告

### 1.1 现有模型

- 授权策略由 `MOBILE_AUTHORIZATION_POLICY` 决定：
  - `g4b-one-job-v1`（Legacy）：单作业一次性授权，记录在 `mobile_g4b_authorization`，迁移 046 后兼容写入 `mobile_authorization_grants`（policy=Legacy，scope=`analysis+highlights`，`highlight_reanalysis=false`）。
  - `g4b-multi-grant-v2`（Grant）：每个任务关联一条不可变、已消费的 `mobile_authorization_grants` 批次，`authorized_scope_json` 固定三键 `analysis / highlights / highlight_reanalysis`。
- `mobile_highlight_runs.base_version > 0` 表示该高光阶段属于重新分析（对应 scope=`highlight_reanalysis`）；`base_version=0` 为首次高光（scope=`highlights`）。
- 预算门禁 `budget._job_budget_cap` 独立按同一 scope 校验；API/Worker 必须先于供应商调用拒绝无 scope 的任务。

### 1.2 两类授权能力边界（不扩大 Legacy scope）

| 能力 | Legacy `g4b-one-job-v1` | Grant `g4b-multi-grant-v2` |
|---|---|---|
| 首次分析（ASR/总结/高光） | 允许（已消费单任务授权，scope 含 analysis/highlights） | 按任务关联批次 scope（必须含 analysis，高光需 highlights） |
| 高光重新分析 | **永不支持**；不宣告能力、API 入队前 403、Worker 永不执行 | 仅当任务已消费批次 scope 包含 `highlight_reanalysis` |
| 能力宣告 `GET /capabilities` | 启用单任务门禁且策略为 Legacy 时不返回 `highlight_reanalysis` / `highlight_review_budget`；旧客户端按关闭处理 | 服务开启重分析且 `highlights` 可用时返回 |
| 授权过期/撤销（重新分析） | 不适用 | 批次消费后按不可变 consumed 状态执行；到期未消费批次无法提交（409 authorization_expired） |

### 1.3 审计发现的缺陷

1. 原 `require_grant_feature()` 在 Legacy 策略下直接放行，导致 Legacy 任务进入 `highlight-runs` 并创建 queued 任务；Worker 才以 `authorization_scope_mismatch` 拒绝，任务永久 queued。
2. 原 `capabilities()` 在 Legacy 策略下仍宣告 `highlight_reanalysis`，Android 端无法提前识别授权限制。
3. 原 Worker `claim()` 对任意 `GrantRefused` 都直接抛 `StageFailure`，不终结任务、不释放异常路径状态；修复版若把所有 `GrantRefused` 一律终态化又会误伤临时门禁（restore safety gate / 临时存储异常）。
4. `verify_paid_execution` 将临时安全门禁也转换为永久 `StageFailure(False)`，存在把一个全局暂停误判为任务永久失败的隐患。

## 2. API 入队前授权校验

`POST /api/mobile/v1/analysis-jobs/{id}/highlight-runs` 调用链：

1. `MobileService.require_analysis()`：校验恢复安全门禁、模型/存储可用性（503）。
2. `MobileRepository.require_grant_feature(user, id, "highlight_reanalysis")`：
   - 未启用单任务门禁：沿用既有行为；
   - Grant 策略：委托 `authorization.require_job_feature()`，校验任务归属、已消费批次存在/结构完整、owner 一致、批次 scope 包含 `highlight_reanalysis`；
   - Legacy 策略：委托 `authorization.require_legacy_feature()`，校验任务归属与 Legacy 授权记录，并**强制将 `highlight_reanalysis` 视为 false**（即使残留 grant 行被改写为更宽 scope 也拒绝）。
3. `highlights.storage.queue()` 在同一 `BEGIN IMMEDIATE` 事务内再次调用 `check_grant_feature()`，随后校验幂等键、任务状态、`base_result_version`、总结/证据保留期、未决扫描调用、`allow_paid_scan` 与预算相关门禁；全部通过才插入 `mobile_highlight_actions` / `mobile_highlight_runs` 并将 job 置为 `queued`。
4. 拒绝时事务回滚：不写 actions/runs、不改变 job 状态、不占用预算、不调用供应商、不影响既有 `mobile_results` 或审核记录。

### 错误码（Android 与 Backend 对齐）

| HTTP | code | 含义 | retryable | Android 行为 |
|---:|---|---|---|---|
| 403 | `authorization_scope_mismatch` | 当前策略/授权批次不包含当前能力（Legacy 重分析、Grant 缺 scope 等） | false | 本地能力缺失时不发请求；服务端拒绝时明确展示授权限制，禁用继续提交，保留原结果与审核 |
| 409 | `authorization_expired` / `authorization_revoked` | 授权批次过期/撤销（提交新任务时） | false | 明确展示授权状态，保留原结果 |
| 409 | `one_job_limit_reached` | Legacy 单作业授权已消耗 | false | 明确展示限制，保留原结果 |
| 503 | `authorization_gate_unavailable` | 授权记录缺失/结构异常/存储不可用（fail-closed） | 取决于场景 | 展示“授权状态暂时不可用”，保留原结果，可手动重试 |
| 503 | `restore_safety_gate` | 恢复安全门禁生效，付费能力暂停 | false（全局暂停） | 展示服务暂停付费分析，保留原结果 |
| 422 | `unsupported_feature` | 服务未开放高光重分析 | false | 明确展示能力未开放 |

## 3. Worker 状态机变更

### 3.1 错误分类（不再把所有异常统一转永久失败）

| 类别 | 典型错误码 | Worker 处理 | 任务终态 |
|---|---|---|---|
| 永久性授权错误 | `authorization_scope_mismatch`、`authorization_expired`、`authorization_revoked` | `claim()` 与 `verify_paid_execution()` 均识别为永久拒绝；写入安全错误码/消息与 `retryable=false`，释放 lease/`mobile_slots`，不产生供应商调用 | 有已发布结果为 `partial_failed`（保留 `result_version` 与 `mobile_results`），否则 `failed`；重置 worker 后不再领取 |
| 临时安全门禁 | `restore_safety_gate` | `claim()` 设置内存 `safety_gate` 保持任务 queued；已 claim 后触发则由 `AuthorizationHold` + `defer()` 回退为 queued、模块恢复 `pending`、释放 lease 与 slot，不调用供应商 | 保持 queued，门禁解除/修复后可继续 |
| 临时授权/存储门禁 | `authorization_gate_unavailable`（授权记录暂时不可读/结构异常） | `claim()` 事务回滚、抛 `StageFailure(retryable=True)`，任务保持 queued；paid 执行前校验遇到则 `AuthorizationHold` 回退 queued | 保持 queued，可恢复；不误判永久失败 |
| 可重试供应商错误 | 适配器 `StageFailure(retryable=True)`（超时/429/5xx 等） | 保留既有阶段失败与 `retryable=true` 语义及手动重试入口 | 既有 `failed`/`partial_failed` + retryable |
| 参数/校验类永久错误 | 适配器 `StageFailure(retryable=False)`、`result_too_large` 等 | 保留既有永久失败语义 | `failed`/`partial_failed`，不自动重试 |
| Worker 进程异常/崩溃 | lease 过期/重启 | 保留既有 lease/epoch 恢复与 `operation_id` 幂等语义 | 由租约恢复继续，不重复调用 |
| 用户取消 | cancel API | 保留既有 `cancelling`/`cancelled` 与在途保护 | `cancelled`，不改账本 |

### 3.2 事务一致性

- `refuse()` 在同一事务内更新 `mobile_jobs`（state/modules/error/failed_stage/revision/lease）与 `mobile_stages`（pending → failed），条件释放 `mobile_slots`；不触碰 `mobile_results`、`mobile_budget*`、`mobile_highlight_reviews`。
- `defer()` 在同一事务内恢复 modules 为 pending、job 为 queued、清空 lease 并释放 slot；不写失败错误、不改 `result_version`。
- 永久拒绝后 `claim()` 不会再选中该任务（state 非 queued）；重启 Worker 不会重复执行或重试。

## 4. 历史异常任务处理方案

### 4.1 审计方式（只读）

可按以下条件识别历史缺陷任务（只读查询，不自动改写）：

```sql
SELECT j.id, j.owner_id, j.state, j.result_version, j.error_json,
       g.policy, g.authorized_scope_json, r.base_version
FROM mobile_jobs j
LEFT JOIN mobile_authorization_grants g ON g.job_id = j.id
LEFT JOIN mobile_highlight_runs r ON r.job_id = j.id
WHERE j.state = 'queued'
  AND r.base_version > 0
  AND (
    (g.policy = 'g4b-one-job-v1') OR
    (g.job_id IS NOT NULL AND json_extract(g.authorized_scope_json,
       '$.highlight_reanalysis') = 0)
  )
ORDER BY j.updated_ms;
```

### 4.2 安全修复方案（无数据库迁移、无批量改写）

1. **不自动删除历史任务，不修改历史 AI 结果，不篡改费用账本，不重复触发供应商调用，不对所有 queued 任务无差别批量失败。**
2. 修复后的 Worker 在正常领取流程中逐条校验授权：仅命中 `authorization_scope_mismatch` 等永久拒绝的任务会进入明确失败终态（`partial_failed` 且保留原 `result_version`，或 `failed`），并写入安全错误码与 `request_id`；其他正常 queued 任务不受影响。
3. `by-live` 选择规则保持确定性：进行中 > completed > partial_failed > failed > cancelled；被拒绝的重新分析不会覆盖同一直播 ID 的有效 completed 结果；若仅有该任务，返回 `partial_failed` 并携带原已发布结果，而非永久 `pending:queued`。
4. 无数据库修复迁移，因此无需删除/回滚结构；如必须人工处置，仅允许按 4.1 查询核对后单独触发任务重试/取消或前向修复，禁止直接改写 `mobile_results`、`mobile_budget*` 或批量切换所有 queued。

## 5. by-live 查询一致性

- `live_state()` 仅将 `queued/transcribing/normalizing/summarizing/highlighting/cancelling` 映射为 `pending`；明确终态按原值返回。
- `LIVE_RANK` 保持 active(0) > completed(1) > partial_failed(2) > failed(3) > cancelled(4)，同等级按 `created_ms DESC, id DESC`。
- 对 `partial_failed/failed/cancelled` 且 `result_version > 0` 的响应仍返回最新已发布 `result`，确保旧结果可恢复。
- 永久拒绝后的任务不会停留在 active 状态，不会遮蔽历史 completed 结果。

## 6. 自动化测试与验证

新增/扩展：`tests/test_mobile_reanalysis_authorization.py`

- Legacy v1：正常分析/高光权限保留；重分析 API 403 且无 queued/action/run/预算/供应商调用/结果变化；残留授权 scope 被扩大后仍拒绝；能力不宣告 `highlight_reanalysis`；API/Worker 重启后 by-live 仍 completed。
- Grant v2：合法 scope 正常生成新 `result_version`，旧版本 payload 不变，幂等重复请求、重启可继续；无 scope / 缺授权 / 过期授权均不创建 queued；Worker 临时安全门禁（AuthorizationHold + defer）不终结任务且恢复后完成；临时 `authorization_gate_unavailable` 保持 queued 可恢复；历史 stuck scope mismatch 终态化并释放 lease/slot、不重试、不调用供应商。
- 既有测试：`tests/test_mobile_highlight_reviews.py`、`tests/test_mobile_history.py`、`tests/test_mobile_authorization_grants.py`、`tests/test_mobile_one_job_gate.py`、`tests/test_mobile.py`、`tests/test_mobile_highlights.py` 全部保持通过。

实际执行记录（本轮）：

- `tests/test_mobile_reanalysis_authorization.py` + `tests/test_mobile_highlight_reviews.py` + `tests/test_mobile_history.py`：**32 passed**。
- 授权/移动相关回归集合（`test_mobile_reanalysis_authorization.py test_mobile_authorization_grants.py test_mobile_one_job_gate.py test_mobile.py test_mobile_highlights.py test_mobile_history.py test_mobile_highlight_reviews.py`）：**184 passed**。
- `docs/phase-11.3/test_asr_design.py docs/phase-11.4/test_design.py` 等设计检查：**70 passed**。
- 全量 `python -m pytest -q`：**1029 passed, 13 skipped**（跳过项为当前非 root macOS 环境下的既有 Linux 权限测试；耗时约 13m33s）。

## 7. 联合真机 E2E（AI-04-FIX-02）

Android 仓库 `docs/management/ai-04-e2e/scripts/run_e2e.py` 在真实隔离环境重跑（OPPO PGFM10 / Android 16 / API 36 + 真实 FastAPI API/Worker + 独立 SQLite + 磁盘 Fake OSS + Mock ASR/LLM，零真实付费调用），退出码 0：

- **场景 A（Legacy）**：任务 `job_fdcee0d5591f88b5bbd963633ee24999`（v2）→ Android 能力 `canReanalyzeHighlights=false`、本地 repository 拒绝（不发重分析请求）→ 直接 API 返回 403 `authorization_scope_mismatch`、无新 queued 任务/预算/供应商调用、`highlight_runs` 不变、原 v1/v2 结果与审核完整；API/Worker 重启后再次查询仍 `completed:v2`，能力仍为 false（`legacy-gate-restart` 证据）。
- **场景 B（Grant v2）**：任务 `job_5d93cbc934e772ad9a243f5ef5754e99`（v2）→ 能力 `canReanalyzeHighlights=true` → 主动重新分析生成 v3；v1/v2 payload hash 保持不变、审核迁移（`base=2`, `result=3`, `review_version=2`, `1500–4500ms`）；供应商调用 `{}`、预算 `spent=3520` 不变；API/Worker 重启后再次查询仍 `completed:v3`、审核与历史版本不变（`reanalysis-restart` 证据）。
- 完整报告与证据：Android 仓库 `docs/management/ai-04-e2e/ACCEPTANCE.md`、`docs/management/ai-04-e2e/evidence/e2e-report.json`。

## 8. 最终全量结果

- Backend 全量：`python -m pytest -q` → **1029 passed, 13 skipped**（无真实付费调用）。
- Android 全量：JVM 单测 **1180 passed, 0 failed, 0 skipped**；`assembleDebug` / `assembleDebugAndroidTest` 成功；`lintDebug` 成功（JDK21 的 Lint 分析进程在 UAST C1 编译处触发 JVM 崩溃，改用已安装的 JDK17 执行同一任务通过，仅环境规避，未改项目代码/配置）；真实设备 `AiWorkspaceScreenTest` 结果见 Android FIX-02 文档。
- 联合真机 E2E：见第 7 节与 Android `docs/management/ai-04-e2e/ACCEPTANCE.md`。

## 9. 未解决问题与风险

1. 生产库是否存在历史 queued 遗留任务未检查（未访问生产数据库）；上线后由 Worker 首次领取自动安全终结，建议先用第 4.1 只读 SQL 核对数量与归属。
2. 真实付费供应商、真实 OSS、生产迁移/部署未执行（按要求禁止）。
3. 仅单台 OPPO Android 16 / API 36 真机参与 E2E；跨品牌/API 28–35 矩阵未扩大。
4. Grant v2 能力为服务级宣告；单个任务关联批次是否包含 `highlight_reanalysis` 仍可能因授权发放时未勾选该 scope 而拒绝，此时 Android 在服务端 403 后明确展示限制并保留结果，不会进入排队或无限重试。
5. 历史 queued 任务终结不会改变 `mobile_stages` 中既有历史失败记录，也不会删除任务/结果/账本；符合审计保留要求。
