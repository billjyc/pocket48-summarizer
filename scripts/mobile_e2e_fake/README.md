# mobile_e2e_fake — RELEASE-05 零付费隔离 AI 端到端工具

仅用于验收/测试，不进入生产包，不连接外部网络。

## 安全边界（fail-closed）

- 必须设置 `MOBILE_E2E_FAKE=1` 且 `MOBILE_E2E_SANDBOX` 指向临时目录（不得位于仓库内）；
- 拒绝任何非 `e2e-dummy*` 的真实供应商/云密钥；
- 不加载仓库 `.env`（`Settings(_env_file=None, ...)` 显式构造）；不构造 `MobileOSS`；
- 供应商调用全部被 `httpx.MockTransport` 拦截；假 OSS 仅写沙箱目录。

## 组成

- `common.py`：隔离 Settings、磁盘假 OSS（sign/head/delete/put/sign_read）、Mock 供应商传输（ASR/LLM 协议与故障模式）、计数控制。
- `runtime.py`：`api`（真实 FastAPI create_app + 真实 MobileService/Repository/Auth + `/mock-oss` 路由）、`worker`（`worker_cli._run_mobile_worker` + 真实 MobileWorker/MobileAnalysis）、`proxy`（本地 TLS 终止代理，强制 `X-Forwarded-Proto: https`，支持 drop_response/delay 故障注入）、`seed-users`。
- `run_e2e.py`：跨进程场景编排（主链路/超时重试/运行中重启与取消/8 项供应商故障/预算不足），输出 JSON 摘要。

## 运行

```sh
# 依赖：Python 3.12 + requirements.lock + pip install -e . --no-deps
/tmp/pocket48-release-05-python/bin/python scripts/mobile_e2e_fake/run_e2e.py \
  --out /tmp/release05/backend-e2e.json

# 真机联调入口见 Android 仓库 docs/management/release-05/scripts/run_device_e2e.sh
```

- 端口：API 18781、TLS 代理 18780（可用 `MOBILE_E2E_API_PORT` / `MOBILE_E2E_TLS_PORT` 覆盖）。
- 真实付费：本工具不会也无法调用真实供应商；不存在真实计费路径。
