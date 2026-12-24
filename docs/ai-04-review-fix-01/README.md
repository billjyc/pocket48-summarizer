# AI-04 Review Fix 01：云端审核持久化与 Legacy 授权修复（交付记录）

- 分支：`fix/ai-04-review-fix-01`（基于 `feat/ai-04-cloud-analysis-persistence` / `ad185a3`）
- 日期：2026-12-24
- 范围：只处理 D1（高光逐条人工审核云端持久化）、D2（legacy v1 重新分析授权缺陷）及 D3（历史兼容与保留策略报告）。
- 未修改生产服务器、未执行生产 Migration、未修改生产环境变量、未触发真实付费调用、未合并 PR。

## 1. D1 数据模型与 API 设计

### 1.1 现有数据审计结论

- `mobile_jobs.owner_id` 关联登录账号；`mobile_results` 按 `(job_id, result_version)` 保存不可变 AI 原始结果快照。
- 逐条人工审核原先仅存在 Android 本地 `FileAiHighlightReviewStore`，完整卸载后丢失；后端没有对应表/接口。
- `mobile_highlight_runs` 只保存扫描输入、偏好、预算档位和重分析发布版本，不表达逐条人工接受/拒绝/时间调整。

### 1.2 新增表（迁移 `048_mobile_highlight_reviews.sql`）

`mobile_highlight_reviews`：

| 字段 | 说明 |
|---|---|
| `job_id` / `highlight_id` | 联合主键；`job_id` 外键 `mobile_jobs(id) ON DELETE CASCADE` |
| `owner_id` | 认证上下文中的账号，配合 `job_id` 校验隔离 |
| `status` | `pending` / `adopted` / `rejected` |
| `edited_start_ms` / `edited_end_ms` | 用户修改后的区间；必须成对且 `end > start` |
| `base_result_version` | 用户提交审核时所基于的结果版本（审计） |
| `result_version` | 当前审核记录绑定的结果版本；结果版本升级时服务端迁移 |
| `review_version` | 审核记录乐观并发版本，从 1 递增 |
| `updated_at_ms` | 用户最近一次审核写入时间 |
| `last_request_id` / `last_request_digest` | 单条审核更新的幂等键与请求摘要 |

- 人工审核数据与 `mobile_results` 完全分离，**不会覆盖 AI 原始推荐结果**。
- 索引：`mobile_highlight_reviews(owner_id, job_id, highlight_id)`。
- 生命周期：任务 90 天清理删除 `mobile_jobs` 时，审核记录随外键 `ON DELETE CASCADE` 清理；AI 结果快照保持原有生命周期。

### 1.3 新增接口

1. `GET /api/mobile/v1/analysis-jobs/{id}/highlight-reviews`
   - 认证账号必须拥有该任务，否则 404，不泄露其他账号数据。
   - 返回 `schema_version`、`job_id`、`result_version`、`reviews[]`。
   - 每条记录返回 `highlight_id`、`status`、可选编辑区间、`base_result_version`、`result_version`、`review_version`、`updated_at_ms`、可选 `conflict`（`highlight_missing` / `range_invalid`）。
   - 任务尚无已发布结果返回 409 `result_not_ready`。
2. `PUT /api/mobile/v1/analysis-jobs/{id}/highlight-reviews/{highlight_id}`
   - 必须携带 `Idempotency-Key`；请求体：`expected_review_version`、`base_result_version`、`status`、可选 `edited_start_ms` / `edited_end_ms`。
   - 校验顺序：任务归属 → 结果就绪 → 同幂等键同内容返回原记录 / 同键不同内容 409 `idempotency_conflict` → `base_result_version` 必须等于当前结果版本（否则 409 `result_version_conflict`）→ `expected_review_version` 必须匹配（否则 409 `review_conflict`）→ 高光存在（409 `highlight_not_found`）→ 时间范围合法（422 `invalid_range`）。
   - 成功写入 `review_version = expected + 1`，返回单条记录。

### 1.4 并发、幂等与版本迁移策略

- 乐观并发：`expected_review_version` 与当前 `review_version` 严格比较；旧设备迟到写入返回 409 `review_conflict`，不覆盖新设备记录。
- 幂等：同一条审核记录重复提交相同 `Idempotency-Key` 且请求体一致时返回原记录，不递增版本；同键不同内容 409。
- 结果版本变化迁移：读取或写入审核时，若记录 `result_version < job.result_version` 且当前结果仍包含同一 `highlight_id`、编辑区间仍在当前原片时长内，服务端自动迁移到新 `result_version` 并递增 `review_version`，保留 `base_result_version` 与用户编辑区间；若高光缺失或区间非法，不静默丢弃数据，保留原记录并在响应中返回 `conflict`。
- 账号隔离：所有读写均按认证 `owner_id` 校验任务与记录归属；跨账号任务返回 404。

## 2. D1 迁移与回滚策略

- 迁移只新增表与索引（`CREATE TABLE IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS`），不修改 `mobile_results`、`mobile_jobs`、授权、预算或费用账本。
- 旧数据库升级：启动初始化自动按序应用 `048`；可重复执行，`PRAGMA foreign_key_check` 为空。
- 回滚策略：
  - 应用代码可回退到不含审核接口的版本；旧代码不读取 `mobile_highlight_reviews`，历史任务/结果不受影响。
  - 如必须彻底回退数据库结构，只能在确认无新审核数据或已备份后手工删除 `mobile_highlight_reviews` 表；不得删除 `mobile_jobs`、`mobile_results` 或费用账本。
  - 未执行任何生产数据库迁移或回滚。

## 3. D2 Legacy 授权重新分析修复

1. `MobileRepository.require_grant_feature` 不再对 legacy 策略直接放行：
   - v2 策略保持 `authorization.require_job_feature`；
   - legacy 策略调用新增的 `authorization.require_legacy_feature`，校验任务归属与 legacy 已消费授权范围，`highlight_reanalysis` 永远不在 legacy v1 范围内，API 入队前直接返回 403 `authorization_scope_mismatch`。
2. `highlights/storage.py::queue` 在同一 `BEGIN IMMEDIATE` 事务内再次调用 `check_grant_feature`，防止绕过 API 创建无法执行的 queued 任务。
3. Worker 拒绝授权终态处理：`MobileWorker.claim` 捕获 `GrantRefused` 后不再仅抛 `StageFailure` 让任务停留 `queued`，而是落库明确终态：
   - 存在已发布结果时置 `partial_failed`，无结果时置 `failed`；
   - 写入 `error_json`（错误码/固定消息/`retryable=false`）与 `failed_stage`，模块标记 `failed`，推进 `revision`，释放 lease/slot；
   - 保留 `result_version` 与既有 `mobile_results` 快照；
   - `by-live` 查询随即返回明确终态（可继续返回原有结果），不再被永久 `pending:queued` 遮蔽。
4. grant v2 的授权 scope、预算账本、审计事件与消费流程未修改。

## 4. 自动化验证（已执行）

- 新增后端测试：
  - `tests/test_mobile_highlight_reviews.py`：审核读写/幂等/两设备乐观并发/账号隔离/参数校验/结果版本迁移与冲突/级联生命周期/迁移 048 前向升级。
  - `tests/test_mobile_reanalysis_authorization.py`：legacy v1 正常分析与高光权限保留但重新分析 403、legacy 卡死任务 Worker 明确终态且原结果保留/`by-live` 不遮蔽、grant v2 合法重分析（幂等、重启、旧版本完整、零额外 Provider 调用、预算/审计不变）、v2 无 scope/无授权拒绝、过期授权拒绝且不创建任务。
- 执行记录（本轮实际执行）：
  - `.venv/bin/python -m pytest -q tests/test_mobile_highlight_reviews.py tests/test_mobile_reanalysis_authorization.py tests/test_mobile_history.py`：**29 passed**。
  - `.venv/bin/python -m pytest -q`：**1026 passed, 13 skipped**（跳过项为当前非 root macOS 环境下的既有 Linux 权限测试）。
  - OpenAPI 快照 `docs/phase-11.1/mobile-v1.openapi.json`、`docs/phase-11.4/mobile-v1.openapi.json` 已重新生成并通过契约测试。
  - 联合真机 E2E：在 Android 仓库 `docs/management/ai-04-e2e/scripts/run_e2e.py` 重新执行（真机 OPPO PGFM10 / Android 16 / API 36 + 真实隔离 API/Worker + 独立 SQLite + Fake OSS + Mock ASR/LLM），退出码 0；D1 卸载重装审核恢复、两设备冲突、结果版本迁移，以及 D2 legacy v1 403 拒绝、grant v2 重分析、API/Worker 重启、旧版本完整性全部通过，详见 Android 仓库 `docs/management/ai-04-e2e/ACCEPTANCE.md` 与 `evidence/e2e-report.json`。真实付费供应商调用 0 次。
- 未验证/待执行：
  - 生产数据库副本迁移演练与生产部署（本轮禁止）。
  - 真实 OSS / ASR / LLM 调用（按要求不调用真实付费供应商）。
  - 真实后端下的 Android UI 手工逐屏冒烟；本轮仅单台 OPPO Android 16 设备，未覆盖 API 28–35 与其他品牌。

## 5. D3 历史兼容与保留策略报告

### 5.1 哪些 AI-04 之前任务可兼容查询

- `live_id` 为空的旧任务仅在以下情况可按直播 ID 查询：`source_json.source_id` 恰好等于直播 ID，或等于旧回放协议前缀 `replay:<liveId>`（`live_jobs()` 回退条件）。
- 旧版本 Android 回放下载链路若已使用 `replay:<liveId>` 作为 `source_id`，这类历史任务可被兼容查询命中（同账号、同直播 ID 多任务时按既有确定性排序规则选择）。

### 5.2 哪些任务无法反查

- 从本地视频导入创建的任务，其 `source_id` 是本地 `VideoAsset.id`（UUID/本地标识），不是直播 ID；服务器无法从该标识可信反推出直播 ID。
- 更早客户端若未采用 `replay:<liveId>` 约定，任务同样不可按直播 ID 查询，只能通过原 `jobId` 访问。

### 5.3 是否存在可信历史映射来源

- 当前后端没有独立保存“任务 → 直播 ID”的历史权威映射表；`mobile_jobs.source_json` 与 `mobile_uploads` 均不包含直播 ID（AI-04 之前）。
- Android 本地 `AiProjectBindingStore` 可能保存部分 `liveId` 关联，但仅限该设备本地、可能随卸载丢失，且无法在服务端验证其与历史 `jobId` 的一致性，不构成可信服务端映射来源。

### 5.4 能否安全建立一次性历史映射

- 不能在不猜测直播 ID 的前提下由服务端自动关联历史记录；禁止根据文件名、上传时间、素材指纹或其它不确定字段猜测映射。
- 可行的保守方案（需产品确认后再实施）：仅允许客户端在本地存在可信项目绑定时显式声明“该 jobId 对应 liveId”，服务端校验账号归属与原任务存在后建立可审计映射；不接受批量自动回填。

### 5.5 90 天任务与结果清理策略评估

- 现状：Worker 在任务终态后 30 天清理中间证据（`mobile_segments`、`mobile_artifacts`、`mobile_highlight_runs`、弹幕等），90 天删除 `mobile_jobs` 并级联删除 `mobile_results`、人工审核记录等。
- 风险：90 天后用户无法再按直播 ID 恢复历史结果与人工审核；即使保留审核记录，其依赖的任务与结果也已删除；30 天后重新分析因 `evidence_expired` 被拒。
- 结论：90 天策略可满足短期成本控制，但不一定满足长期“云端作品/审核恢复”产品需求；需产品决策是否延长或分层保留（例如长期保留结果摘要/人工审核、仅清理音频与中间证据、或提供归档）。本轮不修改生产 TTL。

## 6. 已知风险、未验证事项与结论

1. 联合真机 E2E 已重新执行并通过（Android 仓库 `docs/management/ai-04-e2e/ACCEPTANCE.md`、`evidence/e2e-report.json`）：D1 云端审核持久化/跨安装恢复/两设备冲突/结果版本迁移与 D2 legacy 拒绝/grant v2 重分析/API 与 Worker 重启/旧结果完整性全部 PASS，原 AI-04 核心恢复用例保持 PASS，真实付费调用 0 次。
2. Android 端真实设备 UI 手工逐屏冒烟仍待完成；本轮 UI 状态流转由 JVM ViewModel 测试与 Compose 设备测试覆盖。
3. 仅单台 OPPO Android 16 / API 36 设备可用，API 28–35 及其他品牌兼容性矩阵未扩大。
4. 重新分析复用既有扫描调用，未产生额外 Provider 调用与预算支出；若产品要求重新分析必须重新调用 LLM，需要另行确认语义与实现。
5. 结论：**D1 PASS，D2 PASS，原 AI-04 核心恢复测试保持 PASS，无重复 AI 费用，无账号数据泄露**；未执行生产迁移、生产配置变更、生产部署与自动合并。

## 7. AI-04-FIX-01 增补（批量审核、created_ms、备份校验与双高光 E2E）

在 2026-12-24 真实卸载重装 E2E 发现“人工审核仅本地保存”后，本分支补充：

- 迁移 `049_mobile_highlight_reviews_created_ms.sql`：为 `mobile_highlight_reviews` 增加并回填 `created_ms`；单条与批量写入均显式维护创建/更新时间，更新不清空创建时间。
- 新增批量增量接口 `PUT /api/mobile/v1/analysis-jobs/{id}/highlight-reviews`：原子事务、逐条 `expected_review_version` 乐观并发、逐条幂等摘要（`batch:` 派生键）、整批非法范围/冲突回滚、返回服务端确认的完整 `HighlightReviews`；单条 PUT 与 GET 契约保持不变。
- `scripts/ops_restore.py`：备份校验与一致性 diff 覆盖 `mobile_highlight_reviews`（owner、状态、版本、时间戳、编辑区间）。
- OpenAPI 快照 `docs/phase-11.1/mobile-v1.openapi.json`、`docs/phase-11.4/mobile-v1.openapi.json` 已重新生成。
- 测试：`tests/test_mobile_highlight_reviews.py` 扩至 11 项（批量原子/幂等/冲突/非法范围/跨账号/迁移 049/备份恢复），迁移计数断言更新；实际执行 `pytest -q` 全量 **1032 passed, 13 skipped**。
- E2E：Mock ASR 调整出两条有效高光，真机场景接受 1 条并编辑为 `1500–4500ms`、拒绝 1 条，真实 `adb uninstall` 重装后两条审核与区间完整恢复；详细契约、数据边界与证据见 `docs/ai-04/README.md` 第 10 节及 Android 仓库 `docs/management/ai-04-e2e/ACCEPTANCE.md`。
