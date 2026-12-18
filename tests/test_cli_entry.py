from __future__ import annotations

import asyncio
import io
import logging
from types import SimpleNamespace

from pocket48_summarizer import cli, logsafe, worker_cli


def _capture_root():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root = logging.getLogger()
    root.addHandler(handler)
    old = root.level
    root.setLevel(logging.INFO)
    return stream, handler, root, old


def _cleanup(handler, root, old):
    root.removeHandler(handler)
    root.setLevel(old)


def test_standard_api_entry_imports_work_installs_redaction_and_starts(monkeypatch):
    calls = {}
    stream, handler, root, old = _capture_root()
    try:
        monkeypatch.setattr(
            cli,
            "Settings",
            lambda: SimpleNamespace(
                app_host="127.0.0.1", app_port=8000, web_concurrency_limit=200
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
        assert calls["host"] == "127.0.0.1" and calls["port"] == 8000
        assert all(logsafe._FILTER in h.filters for h in root.handlers)
        log = logging.getLogger("pocket48_summarizer.cli_test")
        log.warning(
            "GET https://example.invalid/x?sig=secret Authorization: Bearer tok_secret"
        )
        try:
            raise RuntimeError("failed https://example.invalid/y?Signature=secret LTAIabcdefghijklmn")
        except RuntimeError:
            log.exception("boom")
        output = stream.getvalue()
        assert "secret" not in output and "tok_secret" not in output
        assert "LTAIabcdefghijklmn" not in output
        assert "?[REDACTED]" in output
    finally:
        _cleanup(handler, root, old)


def test_worker_entry_installs_redaction_and_runs(monkeypatch):
    called = {}

    async def fake_worker():
        called["run"] = True

    stream, handler, root, old = _capture_root()
    try:
        monkeypatch.setattr(worker_cli, "run_worker", fake_worker)
        worker_cli.main()
        assert called == {"run": True}
        assert all(logsafe._FILTER in h.filters for h in root.handlers)
        logging.getLogger("httpx").info(
            "HTTP Request: GET https://dashscope.invalid/r?Signature=secret"
        )
        logging.getLogger("pocket48_summarizer.worker_test").warning(
            "key LTAIabcdefghijklmn"
        )
        output = stream.getvalue()
        assert "secret" not in output and "LTAIabcdefghijklmn" not in output
    finally:
        _cleanup(handler, root, old)
