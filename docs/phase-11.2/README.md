# Phase 11.2 · 音频直传与 Android 联调

[实际 OpenAPI RC.3](../phase-11.1/mobile-v1.openapi.json) · [请求与结果示例](../phase-11.1/examples.json) · [接口测试](../../tests/test_mobile.py)

## 能力协商

登录后请求 GET /api/mobile/v1/capabilities。每次发起云操作前刷新，缺失能力按关闭处理。

| 条件 | upload_enabled | analysis_enabled | highlights_enabled |
|---|---|---|---|
| 无存储，或无适配器且未开放独立上传 | false | false | false |
| 已接入存储，无适配器，显式开放独立上传 | true | false | false |
| 已接入存储和有效分析适配器 | true | true | 跟随适配器 |

默认不开启独立上传。实桶验证与部署分别获得许可后，设置 AUTH_REQUIRED、MOBILE_API_ENABLED、MOBILE_OSS_VERIFIED 为 true，配置 MOBILE_OSS_REGION、私有 OSS 及 HTTPS，在联调环境额外开启 MOBILE_UPLOAD_ONLY_ENABLED。保持同库清理 Worker 运行（独立 `pocket48-worker` 设置 `WORKER_MODE=mobile`/`all`，或专用 `pocket48-mobile-worker`；API 进程不会启动 MobileWorker）。关闭独立上传开关只停止无分析适配器时的新授权，已有登记仍可核验或撤销。新增迁移 044 建立默认关闭的 G4-B 一次性授权门禁（`MOBILE_SINGLE_JOB_GATE_ENABLED`，隔离 G4-B 配置开启；见 `deploy/README.md` §11）。真实云端能力仍需通过 [OSS 门禁](../phase-11.1/README.md)。

独立上传时 profiles 只代表传输接收范围。M4A、audio/mp4、AAC、44100 或 48000 Hz、单或双声道，单件上限 268435456 字节、18000000 毫秒。分析适配器上线后以新 profiles 为准，绑定前再次检查库中原声明。仅开放上传时，界面应明确告知用户本次不会分析。

## Android 操作顺序

1. 手机保留原视频。按最终可播放文件的逻辑时间提取连续音轨。流式计算 SHA256、Base64 MD5 和实际长度。用户同意后开始传输。
2. POST /uploads/audio，持久化 Idempotency-Key 与 upload_id。使用独立 HTTP 客户端向返回的 URL 发送固定长度的 PUT，逐项复现 headers。禁止转发 API 令牌、记录签名或把音频放进 API 请求。单 PUT 断线没有分片续传。
3. PUT 结果不明或重复写入被拒绝时，先 POST /uploads/audio/{id}/complete。若缺对象且签名过期，在两小时预约期内按原键、原声明重签。授权有效期最长 15 分钟。超过预约期重新申请并使用新键。
4. complete 返回 verified，未绑定时 bind_until_ms 是可绑定截止时间（UTC epoch 毫秒），首次核验起 24 小时，重复核验不续期。绑定后该值为空。analysis_enabled=false 时停在“已上传”，不轮询不存在的任务，不自动重传或自动触发付费操作。
5. 用户仍同意且能力可用时，提交原 upload_id，使用持久化的任务创建幂等键。分析关闭时创建返回 503 worker_unavailable，不消耗该键。模型不支持已上传音频时返回 422 unsupported_audio。重新提取前提示用户。
6. 用户取消时先停止手机 PUT，再 DELETE /uploads/audio/{id}。仅允许所有者撤销，重复操作返回 204。登记立即失效，迟到的 complete 无法恢复它。清理器等到最后签名过期且经过五分钟缓冲后才删除，失败退避。若任务绑定先提交，撤销返回 409 upload_bound，此时走任务取消接口。服务端不会删除手机原视频。

## 短回放离线实测

[回放 1338557969588883456](https://h5.48.cn/2019appshare/memberLiveShare/?id=1338557969588883456) 的 83 个分片在开发机临时合并，使用 FFmpeg 复制 AAC 音轨到 M4A。应用服务未下载视频、执行转码或接收媒体字节。

| 指标 | 本次结果 |
|---|---|
| HLS 清单累计时长 | 498.995 秒 |
| TS 视频轨时长 | 499.070 秒 |
| 音频 | AAC-LC，44100 Hz，双声道 |
| M4A 时长与长度 | 499.0761 秒，3,632,367 字节 |
| 首包 PTS | TS 视频 0，音频 25 ms，M4A 音频 0 |
| 逐包对齐 | 输入和输出各 21,435 包，输出 PTS 严格递增，补回 25 ms 后最大差 12 μs |

本样本应传 audio_offset_ms=25。该数值只适用于本次重封装策略。音频尾部略超出视频时按最终源时长求交。Android 需按真机实际输出重新测量。

开发机使用临时数据库、虚构密钥、真实 oss2 V4 签名和 HTTPX MockTransport。模拟 OSS 收取完整 M4A，独立计算两个摘要并核对长度，HEAD 回执通过。FastAPI 授权、核验、创建的请求体分别为 250、0、399 字节，不含请求头和响应。关闭分析时创建被拒绝，注入测试适配器后复用原登记和请求键返回 202 和 job_id。该实验没有验证真实 OSS 鉴签、云端限长、防覆盖、实际网络用量、Android 输出或 ASR 质量。

## 回归命令

在后端根目录运行，测试使用合成数据和模拟存储，不依赖回放链接可用。

```sh
DATA_DIR="$(mktemp -d)" PYTHONPATH=src .venv/bin/python -m pytest -q tests docs/phase-11.1/test_design.py
uvx ruff check src/pocket48_summarizer/mobile tests/test_mobile.py
uv run --no-project --with jsonschema --with openapi-spec-validator python docs/phase-11.1/verify_contract.py
```
