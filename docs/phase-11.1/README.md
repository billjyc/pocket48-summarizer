# Phase 11.1 移动分析 API 与 OSS 直传详细设计

**实现与设计 v1.0.0-rc.3** · Python 基线 `5b91511` · 依据 Android 仓库 `docs/roadmap/muke-next/requirements/Phase11.1_Backend_API_OSS.md` 与 `shared/CONTRACT.md`。本文没有启用服务。双端评审通过后将差异回填共享协议，再以同一份 OpenAPI 冻结 v1。

| 交付物 | 使用方式 |
|---|---|
| [后端源码基线 OpenAPI](baseline.openapi.json) | 本地隔离目录从 FastAPI 0.141.1 的 app.openapi() 导出，65 条路径，未访问生产环境 |
| [FastAPI 实际导出的移动端 OpenAPI](mobile-v1.openapi.json) | 相对服务器路径 /api/mobile/v1，共 12 条路径（含 AI-04 按直播 ID 查询），供 11.2 Mock 联调 |
| [一组关联 JSON](examples.json) | 按 schema 名取值。虚构签名、摘要和格式，仅演示请求及高光失败时如何取回总结 |

### 当前实现与启用条件

- [移动模块](../../src/pocket48_summarizer/mobile/) 由 Web 应用和独立 Worker 装配。默认 `MOBILE_API_ENABLED=false`。启用须设置 `AUTH_REQUIRED=true`，由受信任反代提供 HTTPS，不能接受客户端自行声明的转发协议。独立子应用的规范位于 `/api/mobile/v1/openapi.json`。测试会比较 HTTP 导出值与本目录快照。
- `MOBILE_OSS_VERIFIED` 默认关闭。只有实桶门禁通过后才能开启，并设置 `MOBILE_OSS_REGION`，例如 `cn-beijing`。实现复用现有 OSS 凭据、桶和 HTTPS 端点。当前支持单 PUT、HEAD 和 DELETE。V4 绑定 Content-MD5、Content-Type 和 x-oss-* 头，不能保证云端硬限长。MD5 的保证来自 OSS 校验签名 PUT，HEAD 不一定返回 MD5。禁止仅凭 SHA256 元数据认定已验证内容。
- 当前生产装配没有 ASR 或大模型适配器。默认无模型时不签发上传授权。启用[11.2 独立上传](../phase-11.2/README.md)后可单独授权、核验及撤销音频，analysis_enabled=false，创建和重试任务仍返回 503。测试通过构造器注入 Store 和 Adapter，不提供生产模拟开关。登录、注销、读取已有状态与结果可独立使用。
- Worker 每个阶段写一次检查点。测试适配器每个检查点上限 256 KiB。11.3 接入前须增加长转录分批读写、临时 GET 签名、远端任务 ID 落库、未决提交核对及取消保护。超时和租约恢复沿用原 operation_id，适配器必须核对已有调用。仅明确可安全重复的 StageFailure 允许两次自动重试。
- 清理任务扫描本库登记的过期预约和无依赖对象，成功删除后安排一次延迟复清，失败退避。尚未实现桶级无登记对象对账。终态任务 30 天后清理中间数据和弹幕，90 天后清理任务与快照，未决记录保留。上线前还需确认保留政策、真实模型可用性、实例负载与传输流量。

以下章节包含后续真实云服务的目标行为。当前范围以上述实现说明为准。

### 可执行设计验证

[正式迁移 038](../../src/pocket48_summarizer/migrations/038_mobile_analysis.sql) 在应用初始化时自动执行，即使未开启移动端接口。[事务测试](test_design.py) 在 pytest 临时目录初始化旧库，使用真实 JobRepository 和独立 SQLite 连接验证重复迁移、跨用户绑定限制、20 路重复提交、两个 Worker 抢占与过期恢复、取消和发布的两种提交顺序及并发竞争。时间轴使用合成弹幕，覆盖片头负偏移、末条恰好在终点和提前 1 ms 三种边界。[协议校验脚本](verify_contract.py) 检查 OpenAPI、全部示例、5 小时和 256 MiB 边界及 1,732/2,000/2,001 条输入。

测试中的 SQL 是简化的事务模型，只模拟本地阶段，省略真实远端调用、阶段推进和业务载荷。不能据此判定 HTTP 鉴权、清理、真实任务恢复或手机时轴已通过。[移动 API 集成测试](../../tests/test_mobile.py) 另行验证真实 HTTP 路由、Repository、Worker 和假云服务的交互。迁移依赖 SQLite JSON 函数，测试另用 RETURNING，上线前核对目标运行时。

RC.2 变更依据见[四小时回放实测与验收](long-replay.md)。仅调整移动端候选协议，Web 默认值不变。

## 1. 边界和代码审计

手机保留原视频，提取连续音频，直接 PUT 私有 OSS。API 只收 JSON、签发授权、HEAD 核验及保存任务。Worker 从已验证对象开始，向远程 ASR 提供临时读地址。11.1 只接测试适配器，11.3 接真实转录与总结，11.4 接高光。生产没有可用模型时拒绝新分析，禁止把模拟结果交给用户。无需视频代理、FFmpeg、本地转码、字幕同步、Redis 或新数据库。

| 现有入口或实现 | 复用与隔离决策 |
|---|---|
| app.py:create_app、services.py、worker_cli.py | 保留 TrustedHost、AppError、服务装配和关闭流程。新增 mobile/router.py 与服务依赖。除内嵌 lifespan 外还有独立 Worker 入口，两处均需覆盖 |
| routes.py 的 POST /login、/logout，auth.py 的 AuthService.login、optional_context | Web 表单、303、Cookie 与 CSRF 保持原样。抽出共同的密码与锁定校验，移动端独立发令牌。禁止使用关闭鉴权时的 local 回退 |
| POST /api/jobs、GET /api/jobs/{job_id}/status、POST .../retry | 旧任务按 live_id 复用，带 Web 访问表和管理员分支。移动端按用户和音频隔离，禁止调用 create_or_get_job |
| GET .../transcript、.../danmaku、.../playback-track、.../clip-exports/{clip_id} | 保持原访问控制。移动端仅返回模块状态、总结、高光和证据引用，P0 不开放回放解析、全文或服务端剪辑 |
| models.py 的 JobRecord、JobStage，pipeline.py:ReplayPipeline | 旧流程含 hls.inspect、extract_preview_frame、extract_audio。新增 mobile/schemas.py 和独立 AnalysisRunner，构造器中不注入旧 Pipeline |
| repository.py:claim_next_job、touch_lease，worker.py:DurableWorker | 借用短事务、心跳、维护锁、唤醒模式。在相同进程增加受生命周期管理的 mobile/worker.py，独立 mobile/repository.py，不向旧 jobs 表插行 |
| clients/oss_store.py:OSSStore | 复用内网操作与公网签名端点分离的做法。新增 MobileObjectStore，单独限制前缀和权限。旧 upload(path) 不适用，旧签名 GET 有效期不能直接沿用 |
| db.py、002_auth_and_access.sql 至 037_flip_reports.sql | SQLite WAL、外键、启动文件锁和按文件名迁移继续使用。新增表，不改旧枚举和历史记录 |

## 2. 认证与 API 行为

移动功能开关默认关闭。启用前要求 auth_required=true、受信任反代提供 HTTPS、私有桶及签名配置有效。只信任指定代理传入的协议头。拒绝明文传输，登录请求不得重定向。关闭时不挂载路由。模型未就绪时 analysis_enabled=false，允许读取历史结果。仅当 upload_enabled=false 时 profiles 为空。

1. POST /auth/login 接收 JSON。复用 normalize_username、假哈希、verify_password、账号有效性、锁定与失败计数。排除 local。密码哈希在线程池限并发 1，账号和来源各限 5 次/分钟，失败统一 401，锁定或限流 429。登录成功时事务内复查 active 和密码哈希未变，防止并发改密后旧密码发证。
2. 用 secrets.token_urlsafe(32) 产生不透明 Bearer，库中只保存 token_digest 和绝对过期时间，建议 24 h。仅登录响应返回明文，Cache-Control: no-store。每次请求联查 users，验证 active、有效期与撤销。改密或禁用时在原 AuthRepository 事务同时撤销移动令牌。POST /auth/logout 撤销当前令牌，204。再次使用返回 401。过期重新登录，保留 upload_id、job_id 和幂等键。注销不取消已提交任务，已有 PUT 需等短期授权失效。
3. 除登录外只接受 Authorization: Bearer，忽略 Cookie。所有读写按 owner_id 与资源 ID 同查，子资源经父表回查。管理员也无移动跨用户特权。不存在和不属于本人均返回 404，先鉴权再查幂等记录或访问 OSS。
4. 复用 app.py 的 error 外壳，移动专用处理 AppError、请求验证和未捕获异常。只输出 code、固定安全 message、retryable、服务端 request_id。禁止回显 FastAPI 的 input、SDK 异常正文、请求体或查询串。Web 返回保持不变。

| 操作 | 成功语义 | 客户端恢复 |
|---|---|---|
| GET /capabilities | 200，profiles 按实际验证的容器、MIME、codec、采样率、声道、时长和大小组合列出。features 可含 inline_danmaku、highlights | 初次进入或 422 后刷新，未知能力按关闭处理 |
| POST /uploads/audio | 200，先持久化预约，再签发 Grant。请求必须含 Idempotency-Key | 断网先 complete 探测。同键重签原未验证对象，保持 ID 和键不变，旧授权可能仍有效 |
| POST /uploads/audio/{id}/complete | 空 body，200 Verified。重复完成返回已登记结果 | 409 upload_missing 可重新 PUT，503 oss_unavailable 仅重试核验，422 object_mismatch 隔离后换新键重新申请 |
| DELETE /uploads/audio/{id} | 204，撤销未绑定上传并安排延迟清理 | 已绑定返回 409 upload_bound |
| POST /analysis-jobs | 202 Status，已核验且未绑定的上传才可提交，客户端持久化 job_id | 同键返回原任务当前状态，异键复用同一上传返回 409 upload_bound |
| GET /analysis-jobs/{id} | 200 Status，revision 每次可见变化递增，未知进度 null | 2、4、8、15 秒封顶加抖动，终态停止，忽略旧 revision |
| GET /analysis-jobs/{id}/result | 200 最新已提交的完整快照，允许部分结果，未发布 409 result_not_ready | result_version 增大再读。响应版本可领先状态，按版本单调合并 |
| POST /analysis-jobs/{id}/retry 或 /cancel | 空 body，均需 Idempotency-Key，202 返回当前状态 | 重复取消返回 cancelling/cancelled，已完成返回 409 terminal_state。过期音频且仍需 ASR 返回 410 reupload_required |

写操作的 key 为 1–128 字符，客户端为每次逻辑动作单独生成随机 UUID。唯一域为用户、操作名、key。摘要覆盖路径资源 ID 和严格校验后的规范 JSON（UTF-8、排序键、保留数组顺序、禁止重复键）。同键异参 409 idempotency_conflict。先回放已提交动作，再判断状态与配额。同事务登记动作与资源，冲突重新读取。重签只允许同一声明且未超过预约截止，已核验返回 409 already_verified 并提示 complete。撤销与 complete 本身幂等。429 带 Retry-After，413 拒绝超大 JSON，415 拒绝媒体、表单与压缩体。503 worker_unavailable 不创建任务。

## 3. 上传与对象生命周期

手机在计算 SHA256 的同时计算 Base64 Content-MD5。服务端生成不可预测的 upload_id 和独立 128 位随机键 mobile/v1/audio/{日期}/{随机值}，不接受文件名、bucket、对象键或媒体 URL 作为输入。签发仅限该键的 HTTPS PUT，建议 15 分钟，预约最长 2 小时。Android 使用独立 HTTP 客户端，不转发 API Bearer，不跟随跨域重定向，固定长度并逐项复现 Grant.headers。P0 单 PUT，断线重传整件，不声明支持 multipart。

- 签名绑定 Content-Type、Content-MD5、x-oss-meta-upload-id、x-oss-meta-sha256 和 x-oss-forbid-overwrite:true。桶须禁公共访问，移动授权不得列举、删除、读或写其他键。签名身份只准写临时前缀，后端核验、读签名和删除另授最小权限。禁止可绕过防覆盖的版本配置，实桶重放测试失败则关闭直传。[OSS PutObject](https://www.alibabacloud.com/help/en/oss/developer-reference/putobject)
- 本地 oss2 2.19.1 旧 Auth 的签名串含 MD5、类型和 OSS 头，未绑定 Content-Length，不能承诺硬限长。新路径优先验证 V4 和指定地域，实测额外长度头签名及篡改。无法硬限时明确保留超额存储风险，限制授权频次、预约总量、实际字节告警和清理，超过预算暂停签发。[OSS 签名字段](https://www.alibabacloud.com/help/en/oss/include-signatures-in-the-authorization-header)
- complete 先读本人预约，事务外对库中键 HEAD，再以状态和版本条件更新。比对长度、MIME、上传标识、SHA256 元数据，记录 ETag、可用 CRC64 和核验时间。仅当签名强制 Content-MD5 且 OSS 拒绝错误摘要已实测时返回 oss_content_md5。ETag 不当作 SHA256。元数据不能证明音频内容、时长或真实 SHA256，禁止仅凭声明跨任务命中 ASR 缓存。模型拒绝时标记 invalid_audio。服务端不 GET 媒体探测。
- issued → verified → bound。错误对象进入 rejected。未绑定 verified 保留 24 h，issued 超过预约期拒绝完成。绑定后排队、远程取件、结果尚未持久化和可重试 ASR 失败窗口（建议 24 h）持有引用。ASR 结果持久化且远端不再读取才释放。取消时保留远端读取保护，未知结果等待核对。读签名在实际提交前生成，候选有效期 6 h，ASR 等待超时 4 h，须实测覆盖取件 SLA，超时不代表远端停止，禁止排队时预签。
- 每 10 分钟扫描 20 条，事务内确认无引用、最后签名已过期并留迟到 PUT 缓冲、无未决远端调用，条件改为 deleting，阻断绑定、重签及重试。事务外 DELETE，404 同成功，失败指数退避至 1 h 并告警。过期预约也删除。按前缀分页对账迟到写入和无登记对象，二次查库后删除。桶生命周期兜底必须晚于全部依赖上限，未确定 SLA 前不得配置提前清理。

## 4. 数据模型与增量迁移

迁移 `038_mobile_analysis.sql` 新增 9 张业务表与 1 张限流表。沿用 users.id TEXT，外部 ID 使用随机文本，时间列为 UTC epoch 毫秒 INTEGER，业务区间为整数毫秒。以下各表加 mobile_ 前缀，所有状态列设置 CHECK，所有者外键指向 users。除令牌外不级联删除未清理对象。

| 表及主键 | 必要列、约束和索引 |
|---|---|
| limits | scope、at_ms，按账号摘要、来源摘要或上传者记录限流窗口 |
| tokens(token_digest) | owner_id、created_ms、expires_ms、revoked_ms，索引 owner_id 和 expires_ms |
| uploads(id) | owner_id、object_key UNIQUE、declaration_json、size_bytes、actual_bytes、created_ms、etag、crc64、state、revision、grant_until_ms、reserve_until_ms、verified_ms、retain_until_ms、cleanup_after_ms、delete_attempts。唯一 (owner_id,id)，索引 (state,cleanup_after_ms) |
| jobs(id) | owner_id、upload_id UNIQUE、source_json、audio_json、options_json、danmaku_offset_ms、state、failed_stage、modules_json、error_json、warnings_json、revision、result_version、created_ms、updated_ms、next_run_ms、lease_owner、lease_until_ms、epoch。复合外键 (owner_id,upload_id) → uploads(owner_id,id)，索引 (state,next_run_ms,created_ms) 和 (owner_id,created_ms) |
| actions(owner_id,operation,key) | request_digest、resource_id、created_ms、expires_ms。保存资源引用，禁止持久化签名。保留到资源过期后至少 24 h，客户端不得复用旧 key |
| danmaku(job_id,seq) | item_id、time_ms、nickname、text，唯一 (job_id,item_id)。保留原序号，相同时间稳定排序 |
| stages(job_id,stage,attempt) | input_digest、adapter_version、submit_state、remote_id、remote_read_until_ms、checkpoint、error_code、started_ms、ended_ms。按 submit_state 索引待核对调用 |
| artifacts(job_id,kind,version,seq) | payload_json、digest，分批写 ASR 原始片段、规范化片段与中间总结。最后写完成标记，读取方仅用完整版本 |
| results(job_id,result_version) | payload_json、created_ms，不可变快照。以上子表 job_id 外键引用 jobs.id |
| slots(id) | 单行 id=1，job_id、epoch、lease_until_ms。与 jobs 同事务抢占和释放，限制多个进程合计一个移动 AI 任务 |

数据库启动由 db.py 文件锁串行化。脚本显式 BEGIN IMMEDIATE 和 COMMIT，建表、索引用 IF NOT EXISTS，单行初始化用 INSERT OR IGNORE。现有 executescript 与 schema_migrations 记录之间可能崩溃，故须测试重复运行与校验表结构。迁移前用 SQLite backup 生成一致副本。先在含旧用户、运行任务及完成任务的副本升级，运行 foreign_key_check、integrity_check，验证迁移重启和旧读写。回滚先停签发和新增任务，排空或冻结远端依赖，保留清理责任，再回旧代码，保留增量表。回滚期间撤销所有移动令牌，防止旧代码改密后恢复旧令牌。禁止直接回灌覆盖升级后 Web 写入。

## 5. 调度、取消与部分结果

```mermaid
sequenceDiagram
    participant A as Android
    participant S as Mobile API
    participant D as SQLite
    participant O as 私有 OSS
    participant W as Mobile Worker
    A->>S: 声明音频
    S->>D: 预约配额和对象键
    S-->>A: Grant
    A->>O: PUT 音频
    A->>S: complete
    S->>O: HEAD
    S->>D: 条件登记 verified
    A->>S: 创建任务
    S->>D: 绑定上传、写任务和幂等记录
    S-->>A: 202 queued
    W->>D: 抢占单槽和任务租约
    W->>W: 按检查点执行适配器
    W->>D: 原子发布版本并释放租约
    A->>S: 查询状态及最新结果
```

**提交。** 校验 source_fingerprint、时长、format、hash 与上传声明的对应关系。源指纹由客户端提供，只用于身份匹配。拒绝不连续映射、无交集和超出能力的音频。事务内复查用户、配额、verified、未过期，写入任务、弹幕和 actions。空闲时每 2 秒轮询，阶段完成后立即尝试领取。禁止跨网络持有事务。

**抢占。** Worker 遵守 worker_maintenance_path 和 shared_runtime_lock。先恢复到期租约，再按 next_run_ms、created_ms、id 取到期队列。BEGIN IMMEDIATE 内同时更新 slots 与 jobs，epoch 加一，初始租约 90 s、每 30 s 续租。每次提交检查 job_id、lease_owner、epoch、租约有效和期望状态，任一更新行数非 1 则回滚、停止后续调用。租约丢失仅能阻止旧写入，无法撤回已发请求。两个入口共享同一 SQLite，禁止各自用进程信号量代替全局槽位。

| 事件 | 事务内状态和恢复点 |
|---|---|
| 正常执行 | queued → transcribing → normalizing → summarizing → highlighting → completed。未选高光标 skipped，总结后直接完成。无候选以 completed、空数组及原因告警返回 |
| 远程提交 | 先写 submitting 与稳定调用标识，再发送。收到 remote_id 立即持久化。重启有 ID 则继续轮询。无 ID 且可能已发送时标 remote_outcome_unknown，禁止盲目重发，保留依赖和并发预算直至核对或确认远端截止 |
| 阶段失败 | 无可用结果为 failed，有已完成总结为 partial_failed。仅对安全可重放的超时、429、5xx 最多自动重试 2 次，退避 5/30 s 加抖动并尊重 Retry-After。参数错误不重试。永久性授权范围错误（authorization_scope_mismatch / authorization_expired / authorization_revoked）直接进入明确失败终态（保留已发布 result_version），不重试、不留在 queued |
| 临时授权/安全门禁 | restore_safety_gate 或临时授权门禁不可用：不标记失败，Worker 保持/回退任务为 queued 并释放 lease，门禁恢复或状态修复后从原阶段继续；不产生供应商调用 |
| 手动 retry | 仅允许 retryable 的 failed 或 partial_failed。记录新 attempt、清除当前错误，回 queued 后按检查点直达失败阶段。规范化读原 ASR，总结读规范片段，高光读已完成总结，不重新计费 ASR |
| 排队取消 | 未有远端依赖时 queued → cancelled，冻结未完成模块并释放对象引用 |
| 运行取消 | 条件改为 cancelling，阻止下一阶段和成功写入。当前持有者或恢复者按取消分支收尾，转 cancelled。远程无法撤销时返回 remote_may_bill，保留独立远端追踪和槽位直到确认结束。迟到响应仅更新清理依据 |
| 取消撞上完成 | SQLite 先提交者胜。完成先提交则取消返回 409，取消先提交则完成 CAS 失败。恢复器优先处理 cancelling，禁止重新排队执行 |
| 停机或崩溃 | 停止领新任务，等待有界收尾，未完成的由租约恢复。已完成步骤按完整检查点跳过，未完整分批数据按版本丢弃或续写。捕获取消后传播，不能转普通失败 |

**版本。** revision 覆盖所有可见状态变化，result_version 从 0 开始。总结成功即可发布 v1，高光成功或部分失败再发布下一版。若合并提交总结和高光失败，也可直接发布样例中的 v1。写 results、更新模块和版本指针同事务完成。结果中的 modules 表示快照当时状态，重试期间旧结果可读。返回体上限 256 KiB，按 UTF-8 编码后检查，超限先去可选摘录再按排名截断候选并写 warnings，必需总结超限则结构化失败。原始转录不进入返回模型。

**时间与缓存。** ASR 原始时间加 audio_offset_ms 一次，弹幕原时间加 offset_ms 一次。例如样例音频 11000 ms、弹幕 12200 ms 均映射至视频 12000 ms。按 [0,duration_ms) 求交，空区间剔除并告警。章节和高光须满足 0 ≤ start < end ≤ duration。证据 ID 必须存在，score 仅供排序。输入摘要包含权限域、已验证对象身份、模型参数和规范化版本，另存源映射。总结增加转录版本、映射和 prompt，高光增加弹幕摘要、偏移和算法版本。P0 仅复用本任务检查点。调整模板、剪辑和本地审核不触发 API。

## 6. 容量、安全与上线门禁

下列均为 2C4G 初始预算，等待压测。旧 Web 负载必须同时观测。

- 新增 AI 全局 1，等待队列全局 10、每人 2，未绑定预约每人 2，签发每人每小时 6 次。单件建议上限 256 MiB、5 小时，每人每日预约 1 GiB，按现有 quota_day_start_utc 统计。重签不重复计字节但消耗频次。实际取模型与预算较小值。
- ASGI 在模型解析前累计流式字节数，登录 4 KiB、其他 JSON 256 KiB。inline 最多 2000 条，昵称 64、文本 512 字符。无用户同意只发 none。超限显式提示，用户可选择不传弹幕。长 LRC 分批和 replay_id 尚无授权与分批协议，不可静默截断，若 11.2 需首发支持则先扩展契约。
- SQLite 和同步 oss2 经有界线程池调用，OSS 并发 2、超时 10 s；远程 AI 走异步 HTTP。文本按 200 段或 64 KiB 先到者分批，用游标读取，模型再限 token。目标新增 RSS 峰值 ≤256 MiB，状态查询 p95 ≤300 ms。压测不通过先停新增、缩批次，保留状态查询、取消与清理。
- 日志仅记 request_id、脱敏资源标识、阶段、耗时和错误码。禁止 Authorization、密码、签名 URL、音频、弹幕和转录进入日志、追踪或报错。按状态汇总预约与实际字节、队深、最老等待、租约恢复、未决远端调用和删除失败。对象删除连续失败 3 次或有超额对象告警。建议转录保存 30 天、总结与高光保存 90 天，转录清理后仅保留已发布结果，重分析需重新确认成本，需产品确认后公布并启用清理。
- 当前 config.py 默认 dashscope_asr_model 为 paraformer-v2，不能据此推断部署值或 M4A 可用。11.2/11.3 联测真实 Android 样本、AAC 重封装、声道和采样率、时长上限、priming、读取 SLA 与签名过期。通过前不能宣称支持对应 profile。

## 7. 实施与可复现验收

下表为最终验收目标，当前已落地的接口测试集中在 tests/test_mobile.py。使用 tests/conftest.py 临时数据库、两个普通用户、一个管理员、可控时钟、FakeOSS 和带 barrier 的 FakeAnalysisAdapter。HTTPX ASGITransport 配合应用 lifespan，显式启停 Worker。禁止使用生产数据或真实计费调用。

| 验收分组 | 必须断言 |
|---|---|
| test_mobile_auth.py | local 关闭、锁定、过期、注销、改密和禁用。B 和管理员分别操作 A 的所有资源均 404，FakeOSS 调用数不增加，Web Cookie/CSRF 旧测试通过 |
| test_mobile_uploads.py | 签名到期、篡改头、错误键、缺对象、长度或 MIME 错误、错误 MD5、重复完成、并发清理和绑定、迟到 PUT、删除失败后恢复 |
| test_mobile_jobs.py | 同键并发 20 次仅一行任务，同键异参冲突，双 Worker 仅一次领取。用 barrier 分别让取消和完成先提交，过期持有者更新 0 行。模拟提交前后崩溃和远端未知结果 |
| test_mobile_results.py | 正负偏移、同刻弹幕、超限体、无弹幕、部分失败后重试，高光失败仍可读总结，ASR 调用计数不变。响应无全文，所有证据可追溯 |
| test_mobile_migration.py | 037 样库升级、重复启动、DDL 已提交但迁移记录缺失、旧任务查询与重试、外键检查、旧 worker 不领取移动任务 |
| test_mobile_budget.py | 合成 3 小时、4:03:35.557 和 5 小时文本与最大并发，记录峰值 RSS、p95、数据库锁等待、HTTP 字节。对 HLS、FFmpeg、媒体 GET 设置调用即失败的替身，断言日志不含测试密钥和样本文本 |

从后端根目录执行以下命令。导入 app.py 会初始化数据库，测试命令显式指定临时数据目录。

```sh
uv run --no-project --with jsonschema --with openapi-spec-validator python docs/phase-11.1/verify_contract.py
DATA_DIR="$(mktemp -d)" PYTHONPATH=src .venv/bin/python -m pytest -q tests/test_mobile.py
DATA_DIR="$(mktemp -d)" PYTHONPATH=src .venv/bin/python -m pytest -q tests docs/phase-11.1/test_design.py
uvx ruff check src/pocket48_summarizer/mobile tests/test_mobile.py
```

实桶须另获批准。在测试私有桶用同一声明分别尝试正常上传、过期、越权改键、缺签名头、错 MD5、超长、重复覆盖、删除后迟到写入。记录 OSS 请求 ID 和状态码，禁止记录完整 URL。对比小文件和大文件的手机分域流量、OSS 入站字节、API 入口/出口字节和后端日志，确认音频仅从手机到 OSS，API 流量不随音频体积线性增长。最终核对未完成对象与预约释放。未通过防覆盖、完整性、鉴权和生命周期门禁不得开放上传。生产配置和部署另行确认。
