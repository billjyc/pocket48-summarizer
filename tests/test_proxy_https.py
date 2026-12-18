from __future__ import annotations

import sys
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from pocket48_summarizer import cli
from pocket48_summarizer.app import create_app
from pocket48_summarizer.auth import AuthRepository, hash_password
from pocket48_summarizer.config import (
    Settings,
    parse_trusted_proxy_networks,
)
from pocket48_summarizer.db import Database
from pocket48_summarizer.errors import ConfigurationError
from pocket48_summarizer.mobile.api import MobileService
from pocket48_summarizer.proxy import TrustedProxyMiddleware
from pocket48_summarizer.repository import JobRepository
from pocket48_summarizer.services import ApplicationServices

BASE = "http://testserver/api/mobile/v1/"


def _settings(tmp_path, **overrides):
    values = {
        "_env_file": None,
        "data_dir": tmp_path,
        "ffmpeg_path": sys.executable,
        "enable_worker": False,
        "mobile_api_enabled": True,
        "auth_required": True,
        "mobile_oss_verified": False,
        "trusted_hosts": "testserver,127.0.0.1,localhost",
        "trusted_proxy_ips": "10.0.0.1",
    }
    values.update(overrides)
    return Settings(**values)


def _repository(tmp_path, settings):
    settings.prepare_directories()
    database = Database(settings.database_path)
    database.initialize()
    return JobRepository(database)


class _Store:
    def sign(self, key, headers, seconds):
        return "https://example.invalid/" + key

    async def head(self, key):
        return None

    async def delete(self, key):
        return None


class _Adapter:
    provenance = None
    sample_rates = (44100,)
    channels = (2,)
    highlights = False

    async def execute(self, stage, operation_id, inputs):
        raise AssertionError("no provider calls in proxy tests")


def _scope(client, headers=(), scheme="http"):
    return {
        "type": "http",
        "method": "GET",
        "path": "/api/mobile/v1/capabilities",
        "scheme": scheme,
        "client": client,
        "server": ("testserver", 80),
        "headers": [(key.lower().encode(), value.encode()) for key, value in headers],
        "query_string": b"",
    }


async def _capture(scope, receive, send):
    captured.append(scope)


captured: list[dict] = []


@pytest.fixture(autouse=True)
def _clear_capture():
    captured.clear()
    yield
    captured.clear()


@pytest.mark.asyncio
async def test_untrusted_peer_cannot_forge_scheme_or_client_address():
    middleware = TrustedProxyMiddleware(
        _capture,
        trusted_proxies=parse_trusted_proxy_networks("10.0.0.1"),
    )
    await middleware(
        _scope(
            ("203.0.113.9", 4444),
            [
                ("X-Forwarded-Proto", "https"),
                ("X-Forwarded-For", "198.51.100.7"),
            ],
        ),
        None,
        None,
    )
    assert captured[0]["scheme"] == "http"
    assert captured[0]["client"] == ("203.0.113.9", 4444)


@pytest.mark.asyncio
async def test_trusted_proxy_without_headers_keeps_plain_http():
    middleware = TrustedProxyMiddleware(
        _capture,
        trusted_proxies=parse_trusted_proxy_networks("10.0.0.1"),
    )
    await middleware(_scope(("10.0.0.1", 4444)), None, None)
    assert captured[0]["scheme"] == "http"
    assert captured[0]["client"] == ("10.0.0.1", 4444)


@pytest.mark.asyncio
async def test_trusted_proxy_applies_single_forwarded_headers():
    middleware = TrustedProxyMiddleware(
        _capture,
        trusted_proxies=parse_trusted_proxy_networks("10.0.0.0/24,2001:db8::/32"),
    )
    await middleware(
        _scope(
            ("10.0.0.5", 4444),
            [
                ("X-Forwarded-Proto", "HTTPS"),
                ("X-Forwarded-For", "198.51.100.7, 203.0.113.8"),
            ],
        ),
        None,
        None,
    )
    assert captured[0]["scheme"] == "https"
    assert captured[0]["client"] == ("203.0.113.8", 4444)

    await middleware(
        _scope(
            ("2001:db8::1", 4444),
            [("X-Forwarded-Proto", "https")],
        ),
        None,
        None,
    )
    assert captured[1]["scheme"] == "https"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "values",
    [
        [("X-Forwarded-Proto", "https"), ("X-Forwarded-Proto", "https")],
        [("X-Forwarded-Proto", "https, https")],
        [("X-Forwarded-Proto", "https,http")],
        [("X-Forwarded-Proto", "http")],
        [("X-Forwarded-Proto", "ftp")],
    ],
)
async def test_ambiguous_or_plain_forwarded_proto_is_ignored(values):
    middleware = TrustedProxyMiddleware(
        _capture,
        trusted_proxies=parse_trusted_proxy_networks("10.0.0.1"),
    )
    await middleware(_scope(("10.0.0.1", 4444), values), None, None)
    assert captured[0]["scheme"] == "http"


@pytest.mark.asyncio
async def test_invalid_or_duplicate_forwarded_for_is_ignored():
    middleware = TrustedProxyMiddleware(
        _capture,
        trusted_proxies=parse_trusted_proxy_networks("10.0.0.1"),
    )
    for headers in (
        [("X-Forwarded-For", "not-an-ip")],
        [
            ("X-Forwarded-For", "198.51.100.7"),
            ("X-Forwarded-For", "198.51.100.8"),
        ],
    ):
        captured.clear()
        await middleware(
            _scope(
                ("10.0.0.1", 4444),
                headers + [("X-Forwarded-Proto", "https")],
            ),
            None,
            None,
        )
        assert captured[0]["scheme"] == "https"
        assert captured[0]["client"] == ("10.0.0.1", 4444)


@pytest.mark.asyncio
async def test_mobile_https_accepts_only_trusted_proxy(tmp_path):
    settings = _settings(tmp_path)
    repository = _repository(tmp_path, settings)
    app = create_app(settings, ApplicationServices(repository=repository))
    trusted = httpx.ASGITransport(app=app, client=("10.0.0.1", 4444))
    async with httpx.AsyncClient(transport=trusted, base_url=BASE) as client:
        response = await client.get(
            "capabilities", headers={"X-Forwarded-Proto": "https"}
        )
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "authentication_required"

        assert (await client.get("capabilities")).status_code == 403

        response = await client.get(
            "capabilities",
            headers=[
                ("X-Forwarded-Proto", "https"),
                ("X-Forwarded-Proto", "https"),
            ],
        )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "https_required"

        response = await client.get(
            "capabilities",
            headers={"X-Forwarded-Proto": "https, http"},
        )
        assert response.status_code == 403

    untrusted = httpx.ASGITransport(app=app, client=("203.0.113.9", 4444))
    async with httpx.AsyncClient(transport=untrusted, base_url=BASE) as client:
        response = await client.get(
            "capabilities", headers={"X-Forwarded-Proto": "https"}
        )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "https_required"

    # Default settings trust no forwarded header at all.
    default = _settings(tmp_path / "default", trusted_proxy_ips="")
    default_repo = _repository(tmp_path / "default", default)
    default_app = create_app(default, ApplicationServices(repository=default_repo))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=default_app, client=("127.0.0.1", 4444)),
        base_url=BASE,
    ) as client:
        response = await client.get(
            "capabilities", headers={"X-Forwarded-Proto": "https"}
        )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "https_required"


@pytest.mark.asyncio
async def test_wrong_host_is_rejected_even_through_trusted_proxy(tmp_path):
    settings = _settings(tmp_path)
    repository = _repository(tmp_path, settings)
    app = create_app(settings, ApplicationServices(repository=repository))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("10.0.0.1", 4444)),
        base_url=BASE,
    ) as client:
        response = await client.get(
            "capabilities",
            headers={
                "Host": "evil.example",
                "X-Forwarded-Proto": "https",
            },
        )
        assert response.status_code == 400


def test_proxy_and_host_settings_are_validated(tmp_path):
    with pytest.raises(ValidationError):
        _settings(tmp_path, trusted_proxy_ips="not-an-ip")
    with pytest.raises(ValidationError):
        _settings(tmp_path, trusted_proxy_ips="0.0.0.0/0")
    with pytest.raises(ValidationError):
        _settings(tmp_path, trusted_proxy_ips="::/0")
    valid = _settings(tmp_path, trusted_proxy_ips=" 127.0.0.1, 10.0.0.0/8 ")
    assert valid.trusted_proxy_ips == "127.0.0.1,10.0.0.0/8"
    assert [str(network) for network in valid.trusted_proxy_networks] == [
        "127.0.0.1/32",
        "10.0.0.0/8",
    ]
    wildcard = _settings(tmp_path, trusted_hosts="*,localhost")
    with pytest.raises(ConfigurationError):
        _ = wildcard.trusted_host_list
    with pytest.raises(ValidationError):
        _settings(tmp_path, app_host="0.0.0.0")
    bound = _settings(
        tmp_path,
        app_host="0.0.0.0",
        allow_remote_bind=True,
        session_cookie_secure=True,
    )
    assert bound.app_host == "0.0.0.0"


def test_web_login_cookies_are_secure_when_configured(tmp_path):
    settings = _settings(
        tmp_path,
        mobile_api_enabled=False,
        auth_required=True,
        session_cookie_secure=True,
        mobile_oss_verified=False,
    )
    settings.prepare_directories()
    database = Database(settings.database_path)
    database.initialize()
    repository = JobRepository(database)
    AuthRepository(database).create_user(
        "alice", "alice", hash_password("test-password-only"), is_admin=False
    )
    app = create_app(settings, ApplicationServices(repository=repository))
    with TestClient(app) as client:
        response = client.post(
            "/login",
            data={"username": "alice", "password": "test-password-only"},
            follow_redirects=False,
        )
    assert response.status_code == 303
    cookies = response.headers.get_list("set-cookie")
    session = [item for item in cookies if item.startswith("p48_session=")]
    csrf = [item for item in cookies if item.startswith("p48_csrf=")]
    assert len(session) == 1 and "Secure" in session[0]
    assert len(csrf) == 1 and "Secure" in csrf[0]

    # Local development on loopback may explicitly use non-Secure cookies.
    local = _settings(
        tmp_path,
        mobile_api_enabled=False,
        auth_required=True,
        session_cookie_secure=False,
        app_host="127.0.0.1",
    )
    assert local.session_cookie_secure is False
    with pytest.raises(ValidationError):
        _settings(
            tmp_path,
            mobile_api_enabled=False,
            auth_required=True,
            session_cookie_secure=False,
            app_host="0.0.0.0",
            allow_remote_bind=True,
        )


def test_api_lifespan_never_starts_mobile_worker(tmp_path):
    settings = _settings(tmp_path, enable_worker=True)
    settings.prepare_directories()
    database = Database(settings.database_path)
    database.initialize()
    repository = JobRepository(database)
    service = MobileService(settings, database, _Store(), _Adapter())
    assert service.worker is not None
    services = ApplicationServices(repository=repository, mobile=service)
    app = create_app(settings, services)
    with TestClient(app):
        assert service.worker.tasks == []
        assert not settings.mobile_worker_lock_path.exists()
        assert not settings.mobile_worker_ready_path.exists()
    assert service.worker.tasks == []


def test_cli_disables_uvicorn_implicit_proxy_headers(monkeypatch):
    calls = {}
    monkeypatch.setattr(
        cli,
        "Settings",
        lambda: SimpleNamespace(
            app_host="127.0.0.1",
            app_port=8000,
            web_concurrency_limit=200,
        ),
    )
    monkeypatch.setattr(cli, "create_app", lambda settings: "APP")
    monkeypatch.setattr(
        cli.uvicorn,
        "run",
        lambda app, **kwargs: calls.update(app=app, **kwargs),
    )
    cli.main()
    assert calls["app"] == "APP"
    assert calls["proxy_headers"] is False
