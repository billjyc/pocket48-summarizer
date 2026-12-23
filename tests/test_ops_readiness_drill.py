from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import ops_readiness_drill as drill  # noqa: E402


def test_prepare_isolated_env_dir_uses_root_service_policy(
    tmp_path, monkeypatch
):
    env_dir = tmp_path / "env"
    chown_calls = []
    monkeypatch.setattr(drill.os, "geteuid", lambda: 0)
    monkeypatch.setattr(drill, "_service_identity", lambda: (1234, 5678))
    monkeypatch.setattr(
        drill.os,
        "chown",
        lambda path, uid, gid: chown_calls.append((Path(path), uid, gid)),
    )
    drill._prepare_isolated_env_dir(env_dir)
    assert chown_calls == [(env_dir, 0, 5678)]
    assert env_dir.stat().st_mode & 0o777 == 0o750


def test_prepare_isolated_env_dir_non_root_keeps_safe_mode(
    tmp_path, monkeypatch
):
    env_dir = tmp_path / "env"
    chown_calls = []
    monkeypatch.setattr(drill.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(drill, "_service_identity", lambda: (1234, 5678))
    monkeypatch.setattr(
        drill.os,
        "chown",
        lambda path, uid, gid: chown_calls.append((Path(path), uid, gid)),
    )
    drill._prepare_isolated_env_dir(env_dir)
    assert chown_calls == []
    assert env_dir.stat().st_mode & 0o777 == 0o750


def test_installer_identity_args_isolated_for_non_root(monkeypatch):
    monkeypatch.setattr(drill.os, "geteuid", lambda: 0)
    assert drill._installer_identity_args() == []
    monkeypatch.setattr(drill.os, "geteuid", lambda: 1000)
    args = drill._installer_identity_args()
    assert args[0] == "--service-user"
    assert args[2] == "--service-group"
    assert args[1] == args[3]
    assert args[1].startswith("pocket48-drill-isolated")


def test_parse_install_output_handles_empty_invalid_and_non_object():
    assert drill._parse_install_output("") == ({}, "empty_stdout")
    payload, error = drill._parse_install_output("{broken")
    assert payload == {}
    assert error and error.startswith("invalid_json")
    assert drill._parse_install_output("[]") == ({}, "non_object_json")
    assert drill._parse_install_output('{"status":"installed"}') == (
        {"status": "installed"},
        None,
    )


def test_install_diagnostics_saves_and_sanitizes_output(tmp_path):
    isolated = tmp_path / "isolated"
    stdout = (
        '{"status":"failed","env":"OPS_ALERT_WEBHOOK_TOKEN=stdout-token-secret"}'
        " broken"
    )
    result = subprocess.CompletedProcess(
        args=["installer"],
        returncode=1,
        stdout=stdout,
        stderr=(
            f"FAIL: unsafe directory {isolated}/etc/pocket48-mobile: "
            "password=drill-secret "
            "OPS_ALERT_WEBHOOK_URL=https://open.feishu.cn/open-apis/bot/v2/hook/secret-hook "
            "OPS_EXTERNAL_WATCHDOG_TOKEN=watchdog-secret "
            "OPS_METRICS_TOKEN=metrics-secret"
        ),
    )
    diagnostics = drill._install_diagnostics(
        result,
        expected_status="installed",
        roots=(tmp_path, tmp_path.resolve()),
    )
    assert diagnostics["returncode"] == 1
    assert diagnostics["expected_status"] == "installed"
    assert diagnostics["actual_status"] is None
    assert diagnostics["stdout_json_error"].startswith("invalid_json")
    assert "stdout-token-secret" not in diagnostics["stdout"]
    assert "OPS_ALERT_WEBHOOK_TOKEN=[REDACTED]" in diagnostics["stdout"]
    assert str(tmp_path) not in diagnostics["stderr"]
    assert "<isolated-root>/isolated/etc/pocket48-mobile" in diagnostics["stderr"]
    for secret in (
        "drill-secret",
        "secret-hook",
        "watchdog-secret",
        "metrics-secret",
    ):
        assert secret not in diagnostics["stderr"]
    assert "OPS_ALERT_WEBHOOK_URL=[REDACTED]" in diagnostics["stderr"]
    assert "OPS_EXTERNAL_WATCHDOG_TOKEN=[REDACTED]" in diagnostics["stderr"]
    assert "OPS_METRICS_TOKEN=[REDACTED]" in diagnostics["stderr"]
    assert "[REDACTED]" in diagnostics["stderr"]


def test_review_fix_drill_reports_install_diagnostics_and_passes(tmp_path):
    report = drill._run_review_fix_drill(tmp_path / "review")
    rollback = report["release_rollback"]
    assert all(rollback.values()), rollback
    diagnostics = report["install_diagnostics"]
    assert diagnostics["failed_checks"] == []
    first = diagnostics["first_install"]
    second = diagnostics["second_install"]
    assert first["returncode"] == 0
    assert first["expected_status"] == "installed"
    assert first["actual_status"] == "installed"
    assert first["stdout_json_error"] is None
    assert '"status": "installed"' in first["stdout"] or (
        '"status":"installed"' in first["stdout"]
    )
    assert "<isolated-root>" in first["stdout"]
    assert second["returncode"] == 0
    assert second["expected_status"] == "unchanged"
    assert second["actual_status"] == "unchanged"
    assert second["stdout_json_error"] is None
    assert '"status": "unchanged"' in second["stdout"] or (
        '"status":"unchanged"' in second["stdout"]
    )
    encoded = json.dumps(diagnostics, ensure_ascii=False)
    assert str(tmp_path) not in encoded
    assert str((tmp_path / "review").resolve()) not in encoded
    if os.geteuid() != 0:
        assert first["ownership_enforced"] is False
        assert second["ownership_enforced"] is False


def test_full_readiness_report_contains_no_known_secrets(tmp_path):
    output = tmp_path / "readiness.json"
    assert drill.main(["--output", str(output)]) == 0
    text = output.read_text(encoding="utf-8")
    report = json.loads(text)
    for marker in (
        "drill-receiver-token-secret",
        "deadman-secret",
        "user-secret",
        "OPS_ALERT_WEBHOOK_TOKEN=",
        "OPS_EXTERNAL_WATCHDOG_TOKEN=",
    ):
        assert marker not in text
    rollback = report["review_fix_01"]["release_rollback"]
    assert all(rollback.values()), rollback
    diagnostics = report["review_fix_01"]["install_diagnostics"]
    assert diagnostics["failed_checks"] == []
    assert diagnostics["first_install"]["actual_status"] == "installed"
    assert diagnostics["second_install"]["actual_status"] == "unchanged"
