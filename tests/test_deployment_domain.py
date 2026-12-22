from __future__ import annotations

import shutil
import ssl
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
DEPLOY_COMMON = ROOT / "scripts" / "deploy-common.sh"
CHECK_SCRIPT = ROOT / "scripts" / "check_deployment_config.py"
CANONICAL_DOMAIN = "api.snh48stats.top"


def run_check(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["python3", str(CHECK_SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def source_common(script: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", f'set -euo pipefail; source "$1"; {script}', "bash", str(DEPLOY_COMMON)],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def healthy_payload(release: str = "a" * 40) -> bytes:
    return (
        f'{{"status":"ok","release":"{release}","worker_enabled":false,'
        '"missing_configuration":[],"emoji_font":"Noto Color Emoji"}'
    ).encode()


class MockHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    status = 200
    payload = healthy_payload()
    delay = 0.0
    expected_host = CANONICAL_DOMAIN
    observed_hosts: list[str] = []

    def do_GET(self):  # noqa: N802
        type(self).observed_hosts.append(self.headers.get("Host", ""))
        if self.delay:
            time.sleep(self.delay)
        if self.headers.get("Host") != self.expected_host:
            body = b'{"error":"bad host"}'
            self.send_response(400)
        else:
            body = type(self).payload
            self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


def start_server(*, tls_cert: Path | None = None, tls_key: Path | None = None):
    handler = type("ScopedHandler", (MockHandler,), {
        "status": 200,
        "payload": healthy_payload(),
        "delay": 0.0,
        "expected_host": CANONICAL_DOMAIN,
        "observed_hosts": [],
    })
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    if tls_cert is not None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certfile=str(tls_cert), keyfile=str(tls_key))
        server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, handler, thread


def stop_server(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def make_self_signed(tmp_path: Path) -> tuple[Path, Path]:
    if shutil.which("openssl") is None:
        pytest.skip("openssl is required for the local TLS check")
    cert = tmp_path / "server.crt"
    key = tmp_path / "server.key"
    result = subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key), "-out", str(cert), "-days", "1",
            "-subj", f"/CN={CANONICAL_DOMAIN}",
            "-addext", f"subjectAltName=DNS:{CANONICAL_DOMAIN}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.skip(f"openssl certificate generation failed: {result.stderr}")
    return cert, key


def test_repository_deployment_domain_is_consistent():
    result = run_check()
    assert result.returncode == 0, result.stderr
    assert CANONICAL_DOMAIN in result.stdout


def test_domain_check_rejects_retired_host_in_active_config(tmp_path):
    for name in ("deploy", "scripts", ".github"):
        shutil.copytree(ROOT / name, tmp_path / name)
    readme = tmp_path / "deploy/README.md"
    readme.write_text(
        (tmp_path / "deploy/README.md").read_text(encoding="utf-8")
        + "\ncurl https://p48.ruokezhang.com/healthz\n",
        encoding="utf-8",
    )
    result = run_check("--root", str(tmp_path))
    assert result.returncode != 0
    assert "p48.ruokezhang.com" in result.stderr


def test_domain_check_rejects_mismatched_base_url(tmp_path):
    for name in ("deploy", "scripts", ".github"):
        shutil.copytree(ROOT / name, tmp_path / name)
    domain_env = tmp_path / "deploy/domain.env"
    domain_env.write_text(
        "PUBLIC_DOMAIN=api.snh48stats.top\nPUBLIC_BASE_URL=https://other.example\n",
        encoding="utf-8",
    )
    result = run_check("--root", str(tmp_path))
    assert result.returncode != 0
    assert "differs" in result.stderr


def test_deploy_common_loads_canonical_domain_and_allows_env_override():
    result = source_common('printf "%s|%s" "$PUBLIC_DOMAIN" "$PUBLIC_BASE_URL"')
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{CANONICAL_DOMAIN}|https://{CANONICAL_DOMAIN}"

    env = {
        **__import__("os").environ,
        "PUBLIC_DOMAIN": "staging.example",
        "PUBLIC_BASE_URL": "https://staging.example",
    }
    overridden = source_common('printf "%s|%s" "$PUBLIC_DOMAIN" "$PUBLIC_BASE_URL"', env=env)
    assert overridden.returncode == 0, overridden.stderr
    assert overridden.stdout == "staging.example|https://staging.example"


@pytest.mark.parametrize(
    "domain,base_url",
    [
        ("api.snh48stats.top", "http://api.snh48stats.top"),
        ("api.snh48stats.top", "https://evil.example"),
        ("api.snh48stats.top", "https://api.snh48stats.top/healthz"),
        ("api.snh48stats.top", "https://user@api.snh48stats.top"),
        ("api.snh48stats.top", "https://api.snh48stats.top?x=1"),
        ("bad domain", "https://bad domain"),
    ],
)
def test_deploy_common_rejects_invalid_public_domain_config(domain, base_url):
    env = {
        **__import__("os").environ,
        "PUBLIC_DOMAIN": domain,
        "PUBLIC_BASE_URL": base_url,
    }
    result = source_common("true", env=env)
    assert result.returncode != 0


def test_slot_health_check_accepts_matching_release_and_sends_canonical_host():
    server, handler, thread = start_server()
    try:
        release = "b" * 40
        handler.payload = healthy_payload(release)
        result = source_common(
            f'POCKET48_SLOT_HEALTH_PORT={server.server_address[1]} '
            f'health_check_slot blue {release}',
        )
        assert result.returncode == 0, result.stderr
        assert handler.observed_hosts == [CANONICAL_DOMAIN]
    finally:
        stop_server(server, thread)


def test_slot_health_check_rejects_version_mismatch():
    server, _handler, thread = start_server()
    try:
        result = source_common(
            f'POCKET48_SLOT_HEALTH_PORT={server.server_address[1]} '
            'health_check_slot blue ' + "c" * 40,
        )
        assert result.returncode != 0
    finally:
        stop_server(server, thread)


def test_slot_health_check_rejects_abnormal_status_code():
    server, handler, thread = start_server()
    handler.status = 503
    handler.payload = b'{"error":"overloaded"}'
    try:
        result = source_common(
            f'POCKET48_SLOT_HEALTH_PORT={server.server_address[1]} '
            'health_check_slot blue ' + "a" * 40,
        )
        assert result.returncode != 0
    finally:
        stop_server(server, thread)


def test_slot_health_check_times_out():
    server, handler, thread = start_server()
    handler.delay = 2.0
    try:
        started = time.monotonic()
        result = source_common(
            f'POCKET48_SLOT_HEALTH_PORT={server.server_address[1]} '
            'POCKET48_HEALTH_MAX_TIME_SECONDS=1 '
            'health_check_slot blue ' + "a" * 40,
        )
        elapsed = time.monotonic() - started
        assert result.returncode != 0
        assert elapsed < 1.9, f"health check did not respect timeout: {elapsed:.2f}s"
    finally:
        stop_server(server, thread)


def test_public_health_check_requires_trusted_tls_and_matching_version(tmp_path):
    cert, key = make_self_signed(tmp_path)
    server, handler, thread = start_server(tls_cert=cert, tls_key=key)
    port = server.server_address[1]
    handler.expected_host = f"{CANONICAL_DOMAIN}:{port}"
    release = "d" * 40
    handler.payload = healthy_payload(release)
    base_env = {
        **__import__("os").environ,
        "PUBLIC_DOMAIN": CANONICAL_DOMAIN,
        "PUBLIC_BASE_URL": f"https://{CANONICAL_DOMAIN}:{port}",
        "POCKET48_PUBLIC_HEALTH_RESOLVE_IP": "127.0.0.1",
    }
    try:
        # A self-signed certificate must fail unless explicitly trusted via CA file.
        cert_error = source_common(
            f"public_health_check {release}",
            env=base_env,
        )
        assert cert_error.returncode != 0

        trusted_env = {**base_env, "POCKET48_PUBLIC_HEALTH_CACERT": str(cert)}
        ok = source_common(f"public_health_check {release}", env=trusted_env)
        assert ok.returncode == 0, ok.stderr

        mismatch = source_common(f"public_health_check {'e' * 40}", env=trusted_env)
        assert mismatch.returncode != 0

        handler.payload = (
            f'{{"status":"ok","release":"{release}","worker_enabled":false,'
            '"missing_configuration":["DASHSCOPE_API_KEY"]}'
        ).encode()
        missing_config = source_common(f"public_health_check {release}", env=trusted_env)
        assert missing_config.returncode != 0

        handler.payload = healthy_payload(release)
        handler.status = 500
        abnormal = source_common(f"public_health_check {release}", env=trusted_env)
        assert abnormal.returncode != 0
    finally:
        stop_server(server, thread)
