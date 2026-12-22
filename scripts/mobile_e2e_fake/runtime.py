#!/usr/bin/env python3
"""RELEASE-05 零付费隔离 E2E 运行时入口（api / worker / proxy / health）。

用法（由 run_e2e.py 或 Android 设备验收脚本编排）：
  MOBILE_E2E_FAKE=1 MOBILE_E2E_SANDBOX=/tmp/r05-sandbox \
    python scripts/mobile_e2e_fake/runtime.py api
  ... runtime.py worker
  ... runtime.py proxy
  ... runtime.py seed-users
"""

from __future__ import annotations

import argparse
import asyncio
import http.client
import http.server
import json
import os
import signal
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

from fastapi import Request
from fastapi.responses import JSONResponse, Response

HERE = Path(__file__).resolve().parent
BACKEND_SRC = HERE.parents[1] / "src"
if str(BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(BACKEND_SRC))
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import common  # noqa: E402


def _seed_users(sandbox: Path) -> None:
    from pocket48_summarizer.auth import AuthRepository, hash_password
    from pocket48_summarizer.db import Database

    settings = common.make_settings(sandbox)
    database = Database(settings.database_path)
    database.initialize()
    repo = AuthRepository(database)
    for name, password in (
        ("alice", common.PASSWORD_ALICE),
        ("bob", common.PASSWORD_BOB),
    ):
        try:
            repo.create_user(name, name.casefold(), hash_password(password), is_admin=False)
        except Exception:  # 已存在即可（隔离沙箱内重复启动）
            pass


def cmd_seed_users(_: argparse.Namespace) -> None:
    sandbox = common.guard()
    _seed_users(sandbox)
    print(json.dumps({"seeded": ["alice", "bob"], "sandbox": str(sandbox)}))


def _build_adapter(settings, store, sandbox: Path):
    from pocket48_summarizer.mobile.analysis import MobileAnalysis

    adapter = MobileAnalysis(settings, store)
    adapter.transport = common.FakeProviderTransport(sandbox)
    return adapter


def cmd_api(args: argparse.Namespace) -> None:
    sandbox = common.guard()
    import uvicorn
    from fastapi import Request
    from fastapi.responses import JSONResponse, Response
    from pocket48_summarizer.app import create_app
    from pocket48_summarizer.db import Database
    from pocket48_summarizer.mobile.api import MobileService
    from pocket48_summarizer.repository import JobRepository
    from pocket48_summarizer.services import ApplicationServices

    settings = common.make_settings(sandbox, gate=not args.no_gate)
    settings.prepare_directories()
    _seed_users(sandbox)
    database = Database(settings.database_path)
    database.initialize()
    repository = JobRepository(database)
    store = common.DiskFakeStore(sandbox, common.tls_port())
    adapter = _build_adapter(settings, store, sandbox)
    service = MobileService(settings, database, store, adapter)
    services = ApplicationServices(repository=repository, mobile=service)
    app = create_app(settings, services)
    app.state.e2e_store = store

    @app.api_route("/mock-oss/{key:path}", methods=["PUT", "GET", "HEAD"])
    async def mock_oss(key: str, request: Request):
        if request.method == "PUT":
            body = await request.body()
            headers = {k.lower(): v for k, v in request.headers.items()}
            status, out = store.store_put(key, headers, body)
            if status != 200:
                return JSONResponse({}, status_code=status)
            return Response(status_code=200, headers=out)
        data = store.store_get(key)
        if data is None:
            return Response(status_code=404)
        if request.method == "HEAD":
            return Response(
                status_code=200,
                headers={"Content-Length": str(len(data)), "Content-Type": "audio/mp4"},
            )
        return Response(content=data, media_type="audio/mp4")

    log_path = sandbox / "api.log"
    if args.port:
        os.environ["MOBILE_E2E_API_PORT"] = str(args.port)
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=common.api_port(),
        log_level="warning",
        proxy_headers=False,
        access_log=False,
    )
    log_path.write_text("api exited\n", encoding="utf-8")


def cmd_worker(_: argparse.Namespace) -> None:
    sandbox = common.guard()
    from pocket48_summarizer import worker_cli
    from pocket48_summarizer.db import Database
    from pocket48_summarizer.mobile.api import MobileService

    settings = common.make_settings(sandbox, gate=not _.no_gate)

    def factory(s, db):
        store = common.DiskFakeStore(sandbox, common.tls_port())
        adapter = _build_adapter(s, store, sandbox)
        return MobileService(s, db, store, adapter)

    worker_cli.create_mobile_service = factory  # type: ignore[assignment]
    asyncio.run(worker_cli._run_mobile_worker(settings))


# --------------------------------------------------------------------------------------
# TLS termination proxy（测试专用；强制 X-Forwarded-Proto: https，支持受控故障注入）
# --------------------------------------------------------------------------------------
class _ProxyState:
    def __init__(self, sandbox: Path, backend_port: int):
        self.sandbox = sandbox
        self.backend_port = backend_port
        self.log_file = sandbox / "proxy-log.jsonl"
        self.fault_file = sandbox / "proxy-faults.json"
        self.lock = threading.Lock()

    def log(self, method: str, path: str, status: int) -> None:
        clean = path.split("?", 1)[0]
        line = json.dumps(
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "method": method,
                "path": clean,
                "status": status,
            },
            ensure_ascii=False,
        )
        with self.lock:
            with self.log_file.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    def take_fault(self, method: str, path: str) -> dict | None:
        clean = path.split("?", 1)[0]
        with self.lock:
            try:
                data = json.loads(self.fault_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
            rules = data.get("rules", [])
            selected = None
            for rule in rules:
                if rule.get("method") and rule["method"] != method:
                    continue
                if rule.get("path_prefix") and not clean.startswith(rule["path_prefix"]):
                    continue
                if rule.get("path_suffix") and not clean.endswith(rule["path_suffix"]):
                    continue
                if int(rule.get("times", 1)) <= 0:
                    continue
                selected = rule
                rule["times"] = int(rule.get("times", 1)) - 1
                break
            if selected is not None:
                tmp = self.fault_file.with_suffix(".tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                tmp.replace(self.fault_file)
            return dict(selected) if selected else None


def _make_proxy_handler(state: _ProxyState):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # noqa: N802
            return

        def _proxy(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            headers = {}
            for key, value in self.headers.items():
                lk = key.lower()
                if lk in (
                    "host",
                    "connection",
                    "content-length",
                    "transfer-encoding",
                    "x-forwarded-proto",
                    "x-forwarded-host",
                    "x-forwarded-for",
                    "forwarded",
                ):
                    continue
                headers[key] = value
            headers["Host"] = self.headers.get("Host") or "127.0.0.1"
            headers["X-Forwarded-Proto"] = "https"
            headers["X-Forwarded-For"] = "127.0.0.1"
            if body or self.command in ("POST", "PUT", "PATCH"):
                headers["Content-Length"] = str(len(body))
            fault = state.take_fault(self.command, self.path)
            try:
                conn = http.client.HTTPConnection("127.0.0.1", state.backend_port, timeout=30)
                conn.request(self.command, self.path, body=body or None, headers=headers)
                response = conn.getresponse()
                data = response.read()
                state.log(self.command, self.path, response.status)
                if fault and fault.get("action") == "drop_response":
                    self.close_connection = True
                    conn.close()
                    return
                if fault and fault.get("action") == "delay":
                    time.sleep(float(fault.get("delay_ms", 1000)) / 1000.0)
                self.send_response(response.status)
                for key, value in response.getheaders():
                    if key.lower() in (
                        "transfer-encoding",
                        "connection",
                        "content-length",
                        "server",
                        "date",
                    ):
                        continue
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if data:
                    self.wfile.write(data)
                conn.close()
            except (BrokenPipeError, ConnectionResetError):
                return
            except Exception as exc:  # noqa: BLE001
                state.log(self.command, self.path, 502)
                payload = json.dumps(
                    {"error": {"code": "proxy_unavailable", "message": type(exc).__name__}}
                ).encode()
                try:
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    return

        do_GET = _proxy
        do_POST = _proxy
        do_DELETE = _proxy
        do_PUT = _proxy
        do_PATCH = _proxy
        do_HEAD = _proxy

    return Handler


def _ensure_tls(sandbox: Path) -> tuple[Path, Path]:
    tls_dir = sandbox / "tls"
    cert, key = tls_dir / "cert.pem", tls_dir / "key.pem"
    if not cert.is_file() or not key.is_file():
        tls_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(key),
                "-out",
                str(cert),
                "-days",
                "7",
                "-subj",
                "/CN=127.0.0.1",
                "-addext",
                "subjectAltName=IP:127.0.0.1,DNS:localhost",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        key.chmod(0o600)
    return cert, key


def cmd_proxy(_: argparse.Namespace) -> None:
    sandbox = common.guard()
    cert, key = _ensure_tls(sandbox)
    state = _ProxyState(sandbox, common.api_port())
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", common.tls_port()), _make_proxy_handler(state)
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(str(cert), str(key))
    server.socket = ctx.wrap_socket(server.socket, server_side=True)

    def stop(*_):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    server.serve_forever()


def main() -> None:
    parser = argparse.ArgumentParser(description="RELEASE-05 zero-paid fake E2E runtime")
    sub = parser.add_subparsers(dest="command", required=True)
    api = sub.add_parser("api")
    api.add_argument("--no-gate", action="store_true", help="disable one-job gate (test-only)")
    api.add_argument("--port", type=int, default=0)
    api.set_defaults(func=cmd_api)
    worker = sub.add_parser("worker")
    worker.add_argument("--no-gate", action="store_true")
    worker.set_defaults(func=cmd_worker)
    proxy = sub.add_parser("proxy")
    proxy.set_defaults(func=cmd_proxy)
    seed = sub.add_parser("seed-users")
    seed.set_defaults(func=cmd_seed_users)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
