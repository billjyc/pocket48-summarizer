"""RELEASE-05 隔离零付费 AI 端到端测试工具（仅测试/验收，不进入生产包）。

- 真实 API 进程（uvicorn + FastAPI create_app + 真实 MobileService/Repository/Auth）
- 真实 Worker 进程（worker_cli._run_mobile_worker + MobileWorker）
- 真实 MobileAnalysis（ASR/LLM 协议、预算账本、校验逻辑）
- 仅替换：httpx MockTransport 模拟 ASR/LLM 供应商（零外部网络、零真实费用）
          磁盘 Fake OSS（sign/head/delete 与 PUT/GET 路由，经本地 TLS 代理）
- 隔离：独立 /tmp 沙箱、独立 SQLite、独立 Maintenance 目录与端口；拒绝加载仓库 .env
"""
