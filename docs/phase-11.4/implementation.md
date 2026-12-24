# 11.4 后端实现与联调

[云端联调记录](cloud-validation.md) 覆盖短场与长场。长场仍需核对结果未知的请求，尚未完成高光质量验收。入口在 src/pocket48_summarizer/mobile/highlights。部署前备份数据库，应用初始化时执行增量迁移 040 和 041，无须单独执行 SQL。保持既有鉴权、OSS 和 11.3 分析配置。默认两个功能开关均关闭。

| 环境变量 | 默认值 | 用途 |
|---|---|---|
| MOBILE_HIGHLIGHTS_ENABLED | false | 开放首次分析的 options.highlights |
| MOBILE_HIGHLIGHT_REANALYSIS_ENABLED | false | 依赖前项，仅在 Grant 策略（或未启用单任务门禁）时宣告并开放 highlight_reanalysis；Legacy v1 不宣告该能力，且 API 在入队前拒绝重分析（403 authorization_scope_mismatch） |
| MOBILE_HIGHLIGHT_TIMEOUT_SECONDS | 180 | 高光单次总超时，取此值与 LLM_TIMEOUT_SECONDS 的较小值，最大 600 秒 |
| MOBILE_HIGHLIGHT_WINDOW_MS | 10000 | 统计窗口，范围 1000–60000 |
| MOBILE_HIGHLIGHT_LAG_MS | 3000 | 反应滞后，范围 0–30000 |

更改配置后重启 API 与 Worker，保持同一套配置。先在隔离环境验证。关闭开关停止接收新的高光请求，已提交任务继续执行。只读结果不受影响。默认 OpenAPI 保持 [11.1](../phase-11.1/mobile-v1.openapi.json)；双开关开启时使用[扩展 OpenAPI](mobile-v1.openapi.json)。

## 手机调用

1. GET /api/mobile/v1/capabilities 检查 highlights_enabled 与 features。使用原创建接口并提供 options.highlights=true。只对用户同意上传的消息使用 inline。首次会调用付费模型。无有效消息走纯语义。静音直接跳过高光。
2. 读任务状态，按 result_version 刷新 /result。结果中的模块状态只反映该快照。高光失败仍可查看总结。空结果先看模块和 warnings，no_semantic_events 表示模型没有提名，below_threshold 包括区间或评分未通过的提名。证据摘录来自锚点原文，可能有转录错误。候选都要人工审核。
3. 能力包含 highlight_reanalysis 时，用户可主动 POST /api/mobile/v1/analysis-jobs/{id}/highlight-runs。沿用 Bearer、JSON 及 Idempotency-Key。请求见 [examples.json 的 reanalysis](examples.json)，base_result_version 换成手机当前快照版本。reuse 继承该快照关联弹幕，none 不参加排名，inline 完整替换。保留原始输入。prefer 和 avoid 不可重复或交叉。Legacy v1（g4b-one-job-v1）不具备该 scope：capabilities 不返回 highlight_reanalysis，API 入队前返回 403 authorization_scope_mismatch，不创建 queued 任务、不消耗预算、不调用供应商、不修改已有结果；客户端旧版/未知能力按关闭处理。Grant v2（g4b-multi-grant-v2）仅在任务关联已消费批次范围包含 highlight_reanalysis 时允许，Worker 对不可恢复授权错误写入明确失败终态，不再永久 queued。
4. 202 表示已入队，200 表示重复请求或排名配置未改变。轮次运行、失败或取消时旧快照不被覆盖。409 version_conflict 先刷新状态；paid_scan_required 先明确授权，再以新键提交 allow_paid_scan=true。410 evidence_expired 不自动重传。相同用户每滚动 24 小时最多 2 次扫描轮次、20 次缓存重排。任务累计上限 64 次、1200000 预留 tokens；每个逻辑调用键最多 1 次且不自动重试。未决请求不可用新键绕过。
5. 服务端仅向模型发送主块和上下文的局部引用、转写文本及主块标记。偏好和弹幕仅在本机参与排名。调整本地审核状态、模板、导出范围不应触发任何分析请求。

## 实现与设计的差异

- 轮次输入直接存 mobile_highlight_runs.comments_json，首轮引用不可变的 mobile_danmaku。重排使用同一任务和递增轮次，活动状态由 mobile_jobs 与 mobile_stages 管理。块缓存按任务、扫描摘要和块号索引，并检查每块输入摘要。扫描参数变化可能需要重新授权。无跨用户缓存。
- 转写按游标顺序读取，规划前限制 12800 句、409600 字节正文。模型调用前按 UTF-8 字节数、schema 及输出上限保守预留，超限整轮失败。最多三个并发请求，空位随时补入新请求。格式错误首轮后补一次，429 走 Worker 退避，5xx、断连及结果未知停止重发。安全失败可按状态中的 retryable 判断。遗留 calling 与 unknown 均须人工核对供应商记录。
- mobile_highlight_calls 保存每次预留量、状态、时间和可获得的 usage。实际用量缺失为 NULL。金额须按供应商账单核算。检查时可按 job_id、run_no 统计请求，禁止将原始弹幕、转写或凭据写入日志。
- 证据保留到首次结果后的 30 天清理窗口；清理时仅处理终态任务，任务与结果沿用现有 90 天策略。重排不延长证据期限。

## 故障隔离与断点恢复

- 在同一个 job_id 和 scan_digest 下按块检查输入摘要及调用记录。已成功返回空数组也算完成。优先派发从未提交的块，再补试有一次明确失败记录的块。每次呼叫前用租约事务复查该块历史，单块上限两次。成功记录缺失载荷或已耗尽次数时禁止再付费。
- 单个超时、断连、5xx 或校验失败不阻塞其他块。一次调度内累计 3 个结果未知时暂停领取，等待已发请求结束。429 走原有退避。取消会向在途 HTTP 请求传播，遗留 calling 保持冻结。其他扫描版本存在未决调用时拒绝切换计划。
- 旧版任务因 highlight_outcome_unknown 进入 partial_failed 后，GET 状态按未完成块及证据保留期计算 retryable。当其为 true，用户可显式 POST 原任务 /retry，携带新 Idempotency-Key。只处理未派发和允许补试的块，可能产生费用。重试前复核同一计划及累计调用预算，绝不触发 ASR 或总结。没有可处理块时返回 409 not_retryable。此操作不解除冻结，不替代供应商核账。
- 只要仍有未决或无有效输出的块，就不会发布完整高光，旧总结可读。已完成的块按原文顺序合并，不能用空数组冒充未返回的块。用户更改偏好或使用新幂等键不会解锁未知请求。
- 041 增加 mobile_highlight_diagnostics，按 job_id、scan_digest、block_no 和 attempt 关联 mobile_highlight_calls。记录 HTTP 状态、可用的请求 ID 和错误分类。未收到响应头时 ID 可能为空。历史请求不回填。诊断不保存输入、模型原文或凭据。耗时用 ended_ms 减 started_ms，费用依据实际账单。

~~~sql
SELECT a.block_no + 1 AS block_number, a.attempt, a.state,
       a.ended_ms - a.started_ms AS elapsed_ms, d.http_status, d.failure_code,
       json_extract(a.usage_json, '$.total_tokens') AS tokens
FROM mobile_highlight_calls a
LEFT JOIN mobile_highlight_diagnostics d USING(job_id,scan_digest,block_no,attempt)
WHERE a.job_id = ?
ORDER BY a.started_ms, a.block_no;
~~~

## 离线验证

~~~sh
.venv/bin/python -m pytest -q
.venv/bin/python -m pytest -q docs/phase-11.3/test_asr_design.py docs/phase-11.4/test_design.py
~~~

测试使用隔离 SQLite、合成转录、模拟 OSS 和 HTTP。真实模型响应、账单、语义召回、命中率、审核时长及独立 Worker 内存须按[验收计划](acceptance.md)另测。11.3 的真实总结数据不能替代本阶段验收。

## 新任务的证据协议 indexed-v2

手机接口和已存候选结构不变。仅新扫描使用块内整数序号，序号从 1 开始，每次请求独立编号。模型返回单个 refs 列表，第一项为主块中的核心句，其余可以包含上下文。示例中第 4 句是核心句，第 2、6 句提供支持。

~~~json
{"events":[{"category":"interaction","title":"回答提问","reason":"解释下次活动安排","refs":[4,2,6],"interest":3,"has_setup":true,"has_outcome":true}]}
~~~

服务端保留第一项为锚点，再按原文顺序还原实际分句 ID。不会把未引用的第 3、5 句加入证据。别名对应同一原句的多个文本切片时，在映射后按原始 ID 去重。拒绝空数组形式的单事件证据、非整数、越界、重复、上下文锚点、超过 20 个引用、额外字段及空文案。无提名仍用空 events。

校验失败后的唯一补试从 041 诊断表读取失败代码，按固定提示纠正错误，去掉只读上下文，完整保留主块并重新编号。仅回传静态提示与本次段落，不回传错误原文。429 使用原请求退避，未知结果继续冻结。每轮发出请求前按实际提示、正文及 schema 重新预留预算。恢复时使用持久化的诊断代码，限制仍为每块唯一一次逻辑调用、全任务 64 次和 1200000 预留 tokens。

旧扫描继续使用原来独立的 anchor 和 refs 字段，重排已发布旧结果优先复用匹配的旧扫描。新协议及提示、校验纠错文案、输出 schema 参与版本摘要。升级不会主动重发旧块、重置累计预算或解锁未知请求。

## 审核时长与类别选择（fusion v2）

新任务首次生成高光默认使用标准档。保留 RC.3 的创建请求格式，初次创建不传档位。可切换档位的客户端应先检查 features 包含 highlight_review_budget，再向现有 POST /api/mobile/v1/analysis-jobs/{id}/highlight-runs 发送下列请求。替换为当前版本号，携带鉴权和新的幂等键。切换时同时传入需保留的 prefer、avoid，未传的偏好按空列表处理。

~~~json
{
  "base_result_version": 2,
  "preferences": {"review_budget": "compact", "prefer": [], "avoid": []},
  "danmaku": {"mode": "reuse"},
  "allow_paid_scan": false
}
~~~

| 显示名称 | preferences.review_budget | 区间并集上限 |
|---|---|---:|
| 精选 | compact | 10% |
| 标准（默认） | standard | 20% |
| 丰富 | extended | 30% |

- 按原视频时长乘以百分比向下取整到毫秒。预算是上限，最多 30 条。重叠部分只计一次。每次试选计算包含完整候选的区间并集，超预算则跳过该候选，继续尝试其他候选。各档独立选取，不保证严格包含。无候选能完整放入时返回空列表、no_candidates 和 review_budget_too_small，可切换到更宽松的档位。
- 延续低活跃强语义片段的保护机制，最多优先考虑 3 条，仍受预算限制。之后每多选入一条同类候选，该类后续片段的选择优先级降低 4 分。显式 prefer 类别每条仅降低 2 分。该调整仅影响入选，展示仍使用原推荐值和稳定顺序。同一类别不设硬性数量上限。
- 档位参与排序摘要，不改变语义扫描缓存键、候选稳定 ID 或 LLM 提示词。旧版 fusion v1 的在途任务按旧规则完成，历史快照不重写。主动重排使用 v2。使用 allow_paid_scan=false 且扫描缓存不可用时返回 409，禁止自动付费补扫。相同配置重放不会创建额外结果版本。
