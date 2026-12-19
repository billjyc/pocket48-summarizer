# 11.3 移动 ASR 和总结接入记录

[设计基线](README.md) · [正式迁移](../../src/pocket48_summarizer/migrations/039_mobile_asr_summary.sql) · [ASR](../../src/pocket48_summarizer/mobile/analysis.py) · [总结](../../src/pocket48_summarizer/mobile/summary.py) · [测试](../../tests/test_mobile.py)

## 接入条件

默认 MOBILE_ANALYSIS_ENABLED=false。启动应用会自动执行 039，即使分析关闭也需要备份现有 SQLite。部署依赖增加 ijson，使用更新后的 requirements.lock。应用和独立 Worker 须使用同版本、同库、同地域配置及相同的模型参数，避免旧 Worker 领取新任务。禁止在生产配置上试跑测试。

启用前确认 11.2 的 HTTPS、移动鉴权、私有 OSS 和防覆盖门禁。MOBILE_API_ENABLED、AUTH_REQUIRED、MOBILE_OSS_VERIFIED、MOBILE_ANALYSIS_ENABLED 均开启，MOBILE_OSS_REGION 与桶匹配。使用现有 ALIYUN_OSS_PUBLIC_ENDPOINT、DASHSCOPE_API_KEY、DASHSCOPE_BASE_URL、DASHSCOPE_ASR_MODEL、LLM_BASE_URL、LLM_API_KEY 和 LLM_MODEL。只支持 paraformer-v2，结果下载严格匹配 MOBILE_RESULT_HOST，默认北京示例域，部署前按地域核实。服务必须能使用签名 GET 读取指定前缀。新开关不会改变 Web 回放的识别配置。

客户端继续使用 RC.3，未新增端点。读取 capabilities，上传并核验后，使用 options.highlights=false、language=zh、danmaku.mode=none 提交。只有经用户同意才开启付费操作。高光不在本次实现内。ASR 解析只取第一音轨，关闭说话人分离与热词。双声道要实测右侧单独发声的场景。

## 运行与恢复

- 持有单槽和租约时才可写检查点。首次提交前 HEAD 比对，签发 6 小时 GET。提交意图先写入，再发送。已知远端 ID 的恢复查询沿用原 ID。没有 ID 且远端结果不明时禁止重发，保留对象、阻止新任务领取；运维须核对供应商记录，当前无自动关联未知任务的管理接口。
- 远端未决记录在后台查询。取消时排队状态尝试远端取消，运行状态等待终态；任务已取消不再发布结果。远端返回终态后才解除未决保护。关闭分析开关会同时停掉分析循环，部署切换前必须先排空或另保留能核对在途任务的 Worker。
- 下载仅限批准域的转录 JSON。最大 64 MiB，临时文件在退出上下文时关闭，采用 ijson 多次扫描，分批持久化句子。需为运行用户提供私有临时目录。音频不会下载至服务。合法空集直接返回原因，非空但无合法时间则失败。音频时间加一次偏移，词保留原时间与映射值。
- 总结按时间和 UTF-8 字节分块，每块最多 200 句、约 6 分钟、6400 字节；最长单句超限返回预算错误。二路或八路归并。模型只能引用本层 ID，服务端计算边界。每次请求上限 8192 输出 tokens（含推理模型的思维链 Token，避免 6 分钟分片在 2048 上限下被截断）。每个节点每个逻辑调用键最多 1 次供应商请求（失败、截断或结果未知均终态，不自动重发），每任务最多 96 次，按输入字节加预留估算 600000 总额度。该预算不等于实测账单。中间结果仅本任务使用。失败时在 `mobile_summary_nodes.error_code` 记录诊断代码（如 `llm_output_truncated`、`timeout`、`schema_invalid`），不保存供应商原始响应。总结失败显示 partial_failed，复用转录与已成功节点。LLM 未知结果禁止自动再发。

## 未验证与差异

真实 OSS、DashScope、LLM、长直播费用和服务器负载未验证，模拟用例不能代替[上线门禁](acceptance.md)。本版没有独立移动 Worker 心跳、跨进程配置同步、真实 token 计量或自动热词选择。能力由配置决定，不代表远端健康。ASR 结果域及音轨支持需实测，提交失败保守视作未知。长句与超预算不会静默截断。生产开放前须复核未知任务处理、结果域出站限制、隐私与成本。

```sh
DATA_DIR="$(mktemp -d)" PYTHONPATH=src .venv/bin/python -m pytest -q tests docs/phase-11.1/test_design.py docs/phase-11.3/test_asr_design.py
uvx ruff check src/pocket48_summarizer/mobile tests/test_mobile.py
```

## 长直播总结并发与章节选择

每个任务按层分批执行，MOBILE_SUMMARY_CONCURRENCY 默认 3，范围 1–6。设为 1 可串行运行。多个任务共享供应商配额时需按总并发调整。每批按输入顺序收集结果，普通失败等待同批请求结束，已完成节点可复用。取消向所有在途请求传播。节点编号、摘要缓存键及 96 次、600000 tokens 的预算保持不变。

超过 8 个转写窗口时，概述取根节点，章节从叶层开始选择去重后不超过 100 章的最细完整层，按开始时间排序。相同标题且证据集合一致的章节只保留一次。这里采用接口上限，放宽设计建议的 40 章，避免 41 个窗口直接退回粗粒度章节。证据保留在对应层的节点中。较短任务沿用根节点章节。已发布结果不回写。

## 超长 ASR 分句

单句序列化超过 65533 字节、正文 JSON 超过 6000 字节或有效时间跨度超过 6 分钟时，检查词时间戳有序、无重叠且位于句内，并核对词文本和标点能完整还原原句。按最多 200 词、目标 60 秒切分，不切开单词。子句使用首尾词时间，保留说话人。无法核对的长句返回 invalid_asr_result。原有页大小和任务容量限制仍生效。
