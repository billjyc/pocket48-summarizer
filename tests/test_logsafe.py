from __future__ import annotations

import io
import logging

import httpx
import pytest

from pocket48_summarizer import logsafe
from pocket48_summarizer.clients.dashscope import DashScopeClient
from pocket48_summarizer.errors import ExternalServiceError, ProviderRejectedError
from pocket48_summarizer.mobile.analysis import definite_rejection

FAKE_URL = (
    "https://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/prod/paraformer-v2/x.json"
    "?Expires=1797000000&OSSAccessKeyId=LTAIFAKEFAKEFAKEFAKE&Signature=FAKESIG%3D"
)
SECRETS = ("Expires=1797000000", "LTAIFAKEFAKEFAKEFAKE", "FAKESIG", "sk-fakefakefakefakefake", "tok_fake_123456")


@pytest.fixture
def captured():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root = logging.getLogger()
    root.addHandler(handler)
    old = root.level
    root.setLevel(logging.DEBUG)
    logsafe.install()
    try:
        yield stream
    finally:
        root.removeHandler(handler)
        root.setLevel(old)


def test_signed_urls_tokens_and_keys_are_masked_in_messages_and_tracebacks(captured):
    log = logging.getLogger("pocket48_summarizer.test")
    log.warning("HTTP Request: GET %s", FAKE_URL)
    log.warning("auth Authorization: Bearer tok_fake_123456 key sk-fakefakefakefakefake")
    try:
        raise ExternalServiceError("x", f"failed {FAKE_URL} password=hunter2", False)
    except ExternalServiceError:
        log.exception("boom")
    out = captured.getvalue()
    for secret in (*SECRETS, "hunter2"):
        assert secret not in out
    assert "dashscope-result-bj.oss-cn-beijing.aliyuncs.com/prod/paraformer-v2/x.json?[REDACTED]" in out


def test_http_and_oss_sdk_request_logs_are_quiet(captured):
    for name in ("httpx", "httpcore", "oss2", "urllib3"):
        logging.getLogger(name).info("HTTP Request: GET %s", FAKE_URL)
        assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING
    assert "Expires=" not in captured.getvalue()


def test_install_is_idempotent(captured):
    logsafe.install()
    logsafe.install()
    root = logging.getLogger()
    assert all(h.filters.count(logsafe._FILTER) <= 1 for h in root.handlers)


def test_create_app_enables_log_hygiene_for_every_entry_point(settings, captured):
    from pocket48_summarizer.app import create_app

    for name in ("httpx", "httpcore", "oss2", "urllib3"):
        logging.getLogger(name).setLevel(logging.INFO)
    create_app(settings)
    for name in ("httpx", "httpcore", "oss2", "urllib3"):
        assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING
    logging.getLogger("pocket48_summarizer.app_test").warning("GET %s", FAKE_URL)
    out = captured.getvalue()
    assert "Expires=" not in out and "LTAIFAKEFAKEFAKEFAKE" not in out and "FAKESIG" not in out


async def test_post_keeps_structured_status_and_code(settings):
    settings.dashscope_api_key = __import__("pydantic").SecretStr("fake-key")

    def handler(request):
        return {
            "quota": httpx.Response(403, json={"code": "AllocationQuota.FreeTierOnly", "message": "m"}),
            "html": httpx.Response(403, text="<html>denied</html>"),
            "late": httpx.Response(403, json={"code": "AccessDenied", "output": {"task_id": "t1"}}),
        }[request.url.path.strip("/")]

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = DashScopeClient(settings, http)
        with pytest.raises(ProviderRejectedError) as quota:
            await client._post("https://dashscope.invalid/quota", json={})
        assert (quota.value.http_status, quota.value.provider_code) == (403, "AllocationQuota.FreeTierOnly")
        assert definite_rejection(quota.value) == "rejected:403:AllocationQuota.FreeTierOnly"
        with pytest.raises(ExternalServiceError) as html:
            await client._post("https://dashscope.invalid/html", json={})
        assert not isinstance(html.value, ProviderRejectedError)
        assert definite_rejection(html.value) is None
        with pytest.raises(ProviderRejectedError) as late:
            await client._post("https://dashscope.invalid/late", json={})
        assert late.value.task_id_present and definite_rejection(late.value) is None


@pytest.mark.parametrize(
    "status,code,expected",
    [
        (403, "AllocationQuota.FreeTierOnly", True),
        (401, "InvalidApiKey", True),
        (403, "Arrearage", False),
        (429, "Throttling", False),
        (500, "InternalError", False),
        (400, "InvalidParameter.Unknown", False),
    ],
)
def test_only_allowlisted_refusals_are_definite(status, code, expected):
    err = ProviderRejectedError("c", "m", False, http_status=status, provider_code=code)
    assert (definite_rejection(err) is not None) is expected
