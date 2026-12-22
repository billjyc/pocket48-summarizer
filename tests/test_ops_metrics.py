from __future__ import annotations

import sys

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from pocket48_summarizer.app import create_app
from pocket48_summarizer.config import Settings
from pocket48_summarizer.metrics import RequestMetrics


def _settings(tmp_path, **overrides):
    values = {
        "_env_file": None,
        "data_dir": tmp_path,
        "enable_worker": False,
        "enable_clipper": False,
        "enable_ai_covers": False,
        "ffmpeg_path": sys.executable,
        **overrides,
    }
    return Settings(**values)


def test_metrics_disabled_by_default_and_requires_token_when_enabled(tmp_path):
    disabled = create_app(_settings(tmp_path / "disabled"))
    with TestClient(disabled) as client:
        assert client.get("/metrics").status_code == 404

    with pytest.raises(ValidationError, match="OPS_METRICS_TOKEN"):
        _settings(tmp_path / "missing-token", ops_metrics_enabled=True)

    enabled = create_app(
        _settings(
            tmp_path / "enabled",
            ops_metrics_enabled=True,
            ops_metrics_token="metrics-secret-token",
        )
    )
    with TestClient(enabled) as client:
        assert client.get("/metrics").status_code == 403
        assert (
            client.get(
                "/metrics", headers={"X-Ops-Token": "wrong"}
            ).status_code
            == 403
        )
        response = client.get(
            "/metrics", headers={"X-Ops-Token": "metrics-secret-token"}
        )
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        payload = response.json()
        assert set(payload["status_classes"]) == {"2xx", "3xx", "4xx", "5xx", "other"}
        assert "+Inf" in payload["latency_buckets"]
        assert "metrics-secret-token" not in response.text


def test_metrics_counts_requests_without_paths_or_secrets(tmp_path):
    app = create_app(
        _settings(
            tmp_path,
            ops_metrics_enabled=True,
            ops_metrics_token="t" * 16,
        )
    )
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        missing = client.get("/definitely-missing?token=secret-query")
        assert missing.status_code in {404, 405}
        response = client.get(
            "/metrics",
            headers={"Authorization": f"Bearer {'t' * 16}"},
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["requests_total"] >= 2
        assert payload["status_classes"]["4xx"] + payload["status_classes"]["2xx"] >= 2
        # Metric keys are fixed; no paths, query strings or tokens appear.
        text = response.text
        assert "secret-query" not in text
        assert "definitely-missing" not in text
        assert "t" * 16 not in text


def test_request_metrics_buckets_and_status_classes():
    metrics = RequestMetrics(wall_clock_ms=lambda: 1000)
    metrics.observe(200, 20)
    metrics.observe(204, 120)
    metrics.observe(302, 300)
    metrics.observe(404, 600)
    metrics.observe(503, 3000)
    metrics.observe(500, 7000)
    snapshot = metrics.snapshot()
    assert snapshot["requests_total"] == 6
    assert snapshot["status_classes"] == {
        "2xx": 2,
        "3xx": 1,
        "4xx": 1,
        "5xx": 2,
        "other": 0,
    }
    assert snapshot["latency_buckets"]["50"] == 1
    assert snapshot["latency_buckets"]["250"] == 1
    assert snapshot["latency_buckets"]["500"] == 1
    assert snapshot["latency_buckets"]["1000"] == 1
    assert snapshot["latency_buckets"]["5000"] == 1
    assert snapshot["latency_buckets"]["+Inf"] == 1
    assert snapshot["duration_sum_ms"] == pytest.approx(11040.0)
