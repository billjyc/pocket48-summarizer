# AI-04 云端 AI 分析结果持久化与按直播 ID 查询

本阶段在不改变既有 `jobId` 查询、幂等、授权、预算、OSS 生命周期和审计语义的前提下，为移动端补齐**账号 + 直播 ID**的历史分析结果检索能力。实现复用现有 `mobile_jobs`、`mobile_results`、`mobile_artifacts` 等 SQLite 模型，仅新增迁移 047 和只读查询接口。

## 1. 数据模型审计（BE-01）

| 检查项 | 现状 |
|---|---|
| 任务与账号 | `mobile_jobs.owner_id` 外键 `users(id)`；`mobile_jobs.upload_id` 通过复合外键 `(owner_id, upload_id) → mobile_uploads(owner_id, id)` 绑定同账号上传 |
| 直播 ID 保存位置 | **审计时未作为一等字段持久化。** `mobile_jobs.source_json` 仅保存客户端传入的 `source_id`、`source_fingerprint`、`duration_ms`；当前 Android 端 `source_id` 是本地 `VideoAsset.id`（UUID），并非直播 ID |
| 同账号同直播 ID 多个任务 | 原模型允许。幂等键只约束同一 Idempotency-Key；授权批次/预算按任务独立，重新授权后可产生多个历史任务 |
| 已完成结果持久化 | 每个发布版本写入不可变 `mobile_results(job_id, result_version, payload_json)`，由 `mobile_jobs.result_version` 指向当前版本；发布与指针更新同事务 |
| 结果字段 | 快照包含 `schema_version`、`job_id`、`result_version`、`source_id/source_fingerprint/duration_ms`、`time_base`、`summary`（overview + chapters）、`highlights`、`modules`、`warnings`、`provenance`（ASR/LLM 模型与 Prompt 版本） |
| 历史任务与音频关联 | `mobile_jobs.upload_id → mobile_uploads.id`。音频对象只在转写阶段使用，结果快照不依赖音频仍然存在 |
| 迁移版本 | 本阶段前最高为 `046_mobile_authorization_grants.sql`；本阶段新增 `047_mobile_jobs_live_id.sql` |

审计结论：**原有数据只能通过已知 jobId 恢复，无法仅凭直播 ID 查询。** 且旧 Android 端上传的 `source_id` 为本地素材 UUID，无法可靠反推出直播 ID，因此不能伪造历史映射。

## 2. 新增/扩展接口（BE-02）

### 2.1 查询历史分析结果

```http
GET /api/mobile/v1/analysis-jobs/by-live/{live_id}
Authorization: Bearer <access_token>
```

- 服务端只从 Bearer 认证上下文取得 `user_id`，不接受客户端传入的 `owner_id`/`user_id`。
- `live_id`：1–128 字符，`^[0-9A-Za-z_-]+$`。
- 成功均返回 `200`，通过 `status` 区分业务结果；401 表示未认证/令牌无效，422 表示参数非法，503 `result_unavailable` 表示已完成任务的结果快照缺失或损坏（安全失败，不回显内部数据）。

响应状态：

| status | 含义 | 返回内容 |
|---|---|---|
| `not_found` | 当前账号没有该直播 ID 的历史任务（含其他账号的任务，不可见） | `schema_version`、`live_id`、`status` |
| `pending` | 任务排队/执行/取消收尾中 | `job_id`、`job_status`（最新阶段）、`revision`、`result_version`、`modules`、`warnings`、`error`；客户端可用既有 `GET /analysis-jobs/{job_id}` 继续轮询 |
| `completed` | 分析已完成 | `job_id`、`job_status`、`revision`、`result_version`、`modules`、`warnings`、`error`、`result`（完整结果快照） |
| `partial_failed` | 部分失败（通常已发布总结） | 同上；若 `result_version > 0` 返回现有 `result`，同时返回安全错误状态 |
| `failed` | 任务失败 | `job_id`、`job_status`、`modules`、`warnings`、安全 `error`；不自动重试、不发起付费调用 |
| `cancelled` | 任务已取消 | 同上；若有已发布快照（如高光重分析被取消）会返回既有 `result` |

`result` 与既有 `GET /analysis-jobs/{job_id}/result` 完全同构（不新增字段，兼容现有移动端严格 JSON 校验）。

示例（completed）：

```json
{
  "schema_version": 1,
  "live_id": "1297967327104274432",
  "status": "completed",
  "job_id": "job_...",
  "job_status": "completed",
  "revision": 8,
  "result_version": 2,
  "modules": {"transcript": "completed", "summary": "completed", "highlights": "completed"},
  "warnings": [],
  "result": {
    "schema_version": 1,
    "job_id": "job_...",
    "result_version": 2,
    "source_id": "...",
    "source_fingerprint": "...",
    "duration_ms": 901000,
    "time_base": "source_video_ms",
    "summary": {"overview": "...", "chapters": []},
    "highlights": [],
    "modules": {"transcript": "completed", "summary": "completed", "highlights": "completed"},
    "warnings": [],
    "provenance": {"asr_model": "paraformer-v2", "llm_model": "...", "prompt_version": "mobile-summary-v1"}
  }
}
```

### 2.2 创建任务时上报直播 ID（向后兼容的扩展）

`POST /api/mobile/v1/analysis-jobs` 的 `source` 增加可选字段 `live_id`：

```json
{
  "source": {
    "source_id": "local-asset-id",
    "source_fingerprint": "fingerprint",
    "duration_ms": 901000,
    "live_id": "1297967327104274432"
  }
}
```

- 旧客户端省略 `live_id` 时行为、存储、幂等摘要与结果响应保持完全不变。
- `live_id` 单独保存到 `mobile_jobs.live_id`，不写入 `source_json`，避免改变结果快照字段和旧客户端严格解析。
- 未上报 `live_id` 的新任务无法按直播 ID 找到（返回 `not_found`）；这是明确的契约要求。

## 3. 结果恢复完整性（BE-03）

可从快照恢复：总结（含章节）、高光候选及证据引用、模块状态、告警、来源模型/Prompt、源身份与时长、发布版本号。返回的是当前最新已发布 `result_version`（含用户通过高光重分析/审核预算档位产生的新版本），不会用较早的 AI 原始版本覆盖较新版本。

当前持久化缺口（不伪造数据）：

1. **ASR 分句文本**保存在 `mobile_segments` / `mobile_artifacts`，属于中间证据，不进入结果快照；终态 30 天后清理。结果快照仍可恢复，但不再提供逐句转写。
2. **逐条高光的接受/拒绝、裁剪后的时间范围等人工审核状态**已在 AI-04 Review Fix 01 中通过 `mobile_highlight_reviews` 与 `GET/PUT /api/mobile/v1/analysis-jobs/{id}/highlight-reviews` 持久化到后端（见 `docs/ai-04-review-fix-01/README.md`）；AI-04 基线阶段该状态仅存在 Android 本地。
3. 任务与结果按既有策略在终态 90 天后清理，清理后查询返回 `not_found`。

## 4. 重复任务保护与选择规则（BE-04）

同一账号、同一直播 ID：

1. 查询接口只读，不创建任务、不触发 ASR/LLM/高光调用、不占用授权或预算。
2. `POST /analysis-jobs` 携带 `live_id` 时，在 `BEGIN IMMEDIATE` 事务内检查是否存在同账号同直播 ID 的进行中/已完成/部分失败任务：
   - 存在则直接返回现有任务（202 + 当前 Status），不消费新授权、不绑定新上传、不产生付费调用；
   - 同一幂等键重放仍按原幂等规则处理；同键不同请求内容返回 409 `idempotency_conflict`。
   - 已失败或已取消的历史任务不阻塞新的显式创建；新创建仍走现有授权、预算与审计流程。失败任务的可重试路径仍是既有 `POST /analysis-jobs/{id}/retry`，高光重分析仍走 `POST /analysis-jobs/{id}/highlight-runs`。
3. 存在多个历史任务时，选择规则固定为：**进行中（queued/transcribing/normalizing/summarizing/highlighting/cancelling） > completed > partial_failed > failed > cancelled**；同等级按 `created_ms DESC, id DESC` 取最新。
4. 直播 ID 只与认证账号绑定，不能跨账号共享或作为全局授权凭证。

## 5. 安全、索引与保留策略（BE-05）

- 所有查询与结果读取均带 `owner_id = 当前认证用户`；其他账号查询返回 `not_found`，不泄露任务是否存在。
- 迁移 047 新增索引：`mobile_jobs(owner_id, live_id, created_ms, id)`，以及对旧数据兼容的表达式索引 `mobile_jobs(owner_id, json_extract(source_json,'$.source_id'))`。
- 旧数据兼容：仅当 `live_id` 为空时，回退匹配 `source_json.source_id == live_id` 或 `replay:<live_id>`（兼容旧协议把直播 ID 作为 `source_id` 的数据）。无法反推的旧 Android UUID 任务保持不可按直播 ID 查询。
- 查询结果不包含 OSS 对象键、签名地址或上传声明。
- 历史结果恢复不依赖原始上传音频：转写完成后上传对象可被清理；终态 30 天清理中间证据/转写/弹幕，90 天清理任务与快照。

## 6. 自动化测试（BE-06）

新增 `tests/test_mobile_history.py`，全部使用隔离 SQLite、Fake OSS、Fake ASR/LLM 适配器，零真实付费调用：

| 需求 | 测试 |
|---|---|
| 同账号同直播 ID 查询已完成结果 | `test_completed_lookup_restores_result_without_side_effects` |
| 不同账号查询同一直播 ID 无法访问 | `test_other_account_cannot_read_same_live_id` |
| 已完成查询不创建新任务 | `test_completed_lookup_restores_result_without_side_effects`、`test_duplicate_create_for_same_live_id_returns_existing_job` |
| 已完成查询不产生新供应商调用 | `test_completed_lookup_restores_result_without_side_effects`、`test_failed_and_cancelled_jobs_are_safe_and_do_not_auto_retry` |
| 正在执行任务可重新发现 | `test_pending_job_is_rediscovered_for_polling` |
| Worker 重启后可恢复 | `test_worker_and_api_restart_still_restore_completed_result` |
| API 重启后仍可查询 | `test_worker_and_api_restart_still_restore_completed_result` |
| 用户审核后的高光范围可恢复 | `test_latest_published_reviewed_highlight_range_is_restored` |
| 同直播 ID 多历史任务选择规则 | `test_multiple_history_selection_rule_is_deterministic` |
| 数据缺失/损坏安全失败 | `test_missing_or_corrupt_result_fails_safely` |
| 未登录被拒绝 | `test_lookup_requires_login_and_valid_live_id` |
| 历史数据兼容性 | `test_legacy_source_id_live_convention_still_resolves`、`test_migration_047_applies_forward_and_preserves_legacy_jobs` |
| 并发重复创建 | `test_concurrent_duplicate_create_creates_only_one_job` |
| 不依赖上传音频 | `test_lookup_does_not_depend_on_uploaded_audio_retention` |

账号隔离报告：不同账号同一 `live_id` 返回 200 + `not_found`，响应不含对方 `job_id`；用对方 `jobId` 访问既有状态/结果接口仍为 404。

幂等与零重复费用报告：查询前后 `mobile_jobs`、`mobile_budget_calls`、`mobile_uploads` 行数与 Fake 适配器调用记录完全一致；8 路并发携带不同幂等键的同直播 ID 创建仅生成 1 个任务；已完成后重复创建返回原任务且无新增调用。

### 本次实际执行记录

- `python -m pytest -q tests/test_mobile_history.py`：**16 passed**（仅 Fake OSS / Fake 适配器，无网络和真实付费调用）。
- `python -m pytest -q`：**1016 passed, 10 skipped, 20 warnings in 341.36s**；跳过项为需要 Linux root 与 `pocket48` 系统账户的既有权限测试（当前 macOS 非 root 环境）。
- `python -m pytest -q docs/phase-11.3/test_asr_design.py docs/phase-11.4/test_design.py`：**22 passed**。
- `python -m compileall -q src`、`git diff --check`、`scripts/verify-color-emoji.py`、`scripts/check_deployment_config.py`：通过。
- `docs/phase-11.1/verify_contract.py` 未执行：本机虚拟环境缺少 `jsonschema` / `openapi-spec-validator` 依赖；对应 OpenAPI 快照测试已由全量 pytest 覆盖通过。
- 未执行：真实设备/真机联调、真实 OSS/ASR/LLM 调用、生产数据库迁移、生产部署。

## 7. 部署与回滚

- 未执行任何生产数据库迁移、生产配置修改、真实付费调用或生产部署。
- 上线时由应用启动初始化自动执行迁移 047（`ALTER TABLE mobile_jobs ADD COLUMN live_id` + 两个索引），无需单独执行 SQL。执行前按既有流程备份数据库；在含旧任务/运行任务的副本上验证 `PRAGMA integrity_check`、`PRAGMA foreign_key_check` 与旧读写。
- 接口在移动 API 启用后自动可用，无新增环境变量；需与 Worker 使用同一套配置。
- 回滚：047 只新增可空列与索引，不删除历史任务、结果或费用账本。旧代码不读取 `live_id` 列和索引，可继续运行；如回退到不含 047 的旧发布，`scripts/rollback_mobile_release.py` 会因数据库迁移版本高于目标发布而拒绝自动回退，应按既有流程保留增量结构，仅回滚应用代码/配置，或前向修复。不要删除历史任务及费用表。

## 8. 结论

1. **现在是否可以只凭直播 ID 找到历史分析结果？** 可以。已认证账号调用 `GET /api/mobile/v1/analysis-jobs/by-live/{live_id}`；前提是任务创建时上报了 `source.live_id`（或旧数据 `source_id` 本身为直播 ID / `replay:<liveId>`）。
2. **卸载重装后是否可以恢复？** 可以。重新登录原账号，携带该直播 ID 查询即可恢复最新已发布结果及 `result_version`；无需原上传音频，也不需要本地任务记录。
3. **是否可能重复调用 ASR/LLM？** 查询接口不产生任何供应商调用；同账号同直播 ID 携带 `live_id` 创建时，进行中/已完成/部分失败任务会直接复用，不会重复消耗授权或费用。已失败/已取消后的显式新分析仍按既有授权、预算、审计执行。
4. **已审核的高光结果是否可以恢复？** 已发布并进入结果快照的最新版本（含高光重分析/审核预算调整后的区间）可以恢复；逐条人工接受/拒绝/裁剪的审核状态已在 AI-04 Review Fix 01 中上云并支持跨安装/跨设备恢复（见 `docs/ai-04-review-fix-01/README.md`）。
5. **哪些历史数据仍有兼容性限制？**
   - AI-04 之前创建、且 `source_id` 为 Android 本地 UUID 的任务没有可反推的直播 ID，无法按直播 ID 查询，只能继续用原 `jobId`；
   - 旧数据若 `source_id` 等于直播 ID 或 `replay:<liveId>`，可通过兼容回退查询；
   - ASR 逐句转写和中间证据不进入结果快照且 30 天后清理；
   - 任务与结果 90 天后清理；逐条人工审核状态已在 AI-04 Review Fix 01 中随任务生命周期持久化到云端（任务清理时级联删除）。

## 9. AI-04-FIX-02 补充（Legacy 授权与 Worker 状态机）

- Legacy `g4b-one-job-v1` 永不包含 `highlight_reanalysis`：`capabilities` 不再宣告该能力，`POST /analysis-jobs/{id}/highlight-runs` 在入队前返回 `403 authorization_scope_mismatch`，不创建 queued 任务、不占用预算/供应商调用、不改写已有结果。
- Worker 将永久授权错误（`authorization_scope_mismatch` / `authorization_expired` / `authorization_revoked`）写入明确失败终态并释放 lease/slot，保留已发布 `result_version`；临时安全门禁/授权门禁错误保持/回退 queued 并可恢复，不产生供应商调用。
- 历史 queued 异常任务无需数据库迁移或批量改写，由 Worker 按任务授权校验逐条安全终结；详见 `docs/ai-04-fix-02/README.md`。
