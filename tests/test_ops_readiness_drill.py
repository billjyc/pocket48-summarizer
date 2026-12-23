from __future__ import annotations

import json
import os
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import ops_readiness_drill as drill  # noqa: E402
import ops_restore  # noqa: E402


def _other_identity(stat_result: os.stat_result) -> tuple[int, int]:
    uid = 1 if stat_result.st_uid != 1 else 2
    gid = 1 if stat_result.st_gid != 1 else 2
    return uid, gid


def _assert_all_drill_scenarios(report: dict) -> None:
    assert report["isolated"] is True
    assert report["production_access"] is False
    monitoring = report["monitoring"]["scenarios"]
    assert monitoring["api_unavailable"]["first_active"] == {
        "api_unavailable": "P0"
    }
    assert monitoring["api_unavailable"]["first_delivered"] == 1
    assert monitoring["api_unavailable"]["duplicate_delivered"] == 0
    assert monitoring["api_unavailable"]["recovery_events"] == [
        "api_unavailable"
    ]
    assert monitoring["api_unavailable"]["receiver_events"] == [
        ["firing", "api_unavailable", "P0"],
        ["recovery", "api_unavailable", "P0"],
    ]
    assert monitoring["api_timeout"] == {
        "reason_is_timeout": True,
        "url_leaked": False,
    }
    worker = monitoring["worker_lost_and_maintenance"]
    assert "worker_unhealthy" in worker["lost_active"]
    assert "queue_backlog" in worker["suppressed_keys"]
    assert "worker_unhealthy" in worker["suppressed_keys"]
    assert "worker_unhealthy" in worker["recovered"]
    assert monitoring["queue_backlog"]["active"] == {"queue_backlog": "P1"}
    assert monitoring["queue_backlog"]["recovered"] == ["queue_backlog"]
    assert monitoring["queue_backlog"]["user_content_redacted"] is True
    assert monitoring["backup_stale"] == {
        "active": {"backup_stale": "P1"},
        "recovered": ["backup_stale"],
    }
    budget = monitoring["budget"]
    assert budget["active"] == {
        "budget_guard": "P1",
        "budget_unknown_calls": "P1",
        "budget_usage_high": "P1",
    }
    assert budget["unknown_alert"] is True
    assert budget["guard_alert"] is True
    assert budget["usage_alert"] is True
    assert "budget_guard" in budget["recovered"]
    retry = monitoring["receiver_outage_retry"]
    assert retry["failed_attempts"] == 1
    assert retry["pending_after_failure"] == 1
    assert retry["delivered_after_retry"] == 1
    assert retry["receiver_events"] == [["firing", "api_unavailable", "P0"]]
    interruption = monitoring["monitor_interruption"]
    assert interruption["active"] == {"monitor_interrupted": "P1"}
    assert interruption["recovered"] == ["monitor_interrupted"]
    assert monitoring["redaction"] == {
        "receiver_token_in_payloads": False,
        "token_in_state": False,
    }

    backup_restore = report["backup_restore"]
    assert backup_restore["backup_script_ok"] is True
    assert backup_restore["wal_committed_data_present"] is True
    assert backup_restore["integrity"] == "ok"
    assert backup_restore["tables"] > 0
    assert backup_restore["migrations"] > 0
    assert backup_restore["restored_state_matches"] is True
    assert backup_restore["restored_migrations"] == backup_restore["migrations"]
    assert backup_restore["corrupt_backup_rejected"] is True
    assert backup_restore["migration_incompatibility_rejected"] is True
    assert backup_restore["restore_failure_rejected"] is True
    assert backup_restore["preserve_dir_present"] is True
    assert backup_restore["safety_gate"] is None

    rollback = report["rollback"]
    assert rollback["new_release_startup_ok"] is True
    assert rollback["new_slot_health_ok"] is False
    assert rollback["old_slot_health_ok"] is True
    assert rollback["rollback_choice"] == "old"
    assert rollback["old_release_restored_startup_ok"] is True
    assert rollback["pending_task_preserved"] is True
    assert rollback["single_worker_second_instance_rejected"] is True
    assert rollback["calling_budget_after_restart"] == {
        "reserved_micros": 0,
        "unknown_micros": 2000,
        "states": ["unknown"],
    }
    assert rollback["repeat_restart_idempotent"] is True
    assert rollback["schema_migrations"] > 0

    review = report["review_fix_01"]
    mobile = review["mobile_layout"]
    assert mobile["monitor_startup_ok"] is True
    assert mobile["database_path_derived"] is True
    assert mobile["independent_worker_identification"] is True
    assert mobile["service_status_unknown"] is True
    assert mobile["memory_pressure"] is True
    assert mobile["certificate_expiry"] == "checked"
    assert mobile["certificate_expiry_ok"] is True
    assert mobile["backup_corruption_detected"] is True
    assert mobile["preflight_status"] == "ok"
    assert mobile["preflight_errors"] == []
    deadman = review["deadman"]
    assert deadman["stale_detected"] is True
    assert deadman["first_delivered"] is True
    assert deadman["deduplicated"] is True
    assert deadman["recovery_delivered"] is True
    assert deadman["events"] == [
        ["firing", "monitor_stopped", "P1"],
        ["recovery", "monitor_stopped", "P1"],
    ]
    assert deadman["external_watchdog"] == "not_configured_pending_authorization"
    assert all(review["release_rollback"].values()), review["release_rollback"]
    diagnostics = review["install_diagnostics"]
    assert diagnostics["failed_checks"] == []
    assert diagnostics["first_install"]["actual_status"] == "installed"
    assert diagnostics["second_install"]["actual_status"] == "unchanged"


def test_isolated_drill_root_is_traversable_but_not_listable():
    with drill._isolated_drill_root() as root:
        stat_result = root.stat()
        assert stat_result.st_mode & 0o777 == drill.ISOLATED_TRAVERSABLE_DIR_MODE
        other_uid, other_gid = _other_identity(stat_result)
        assert ops_restore._mode_allows(
            stat_result, other_uid, other_gid, execute=True
        )
        assert not ops_restore._mode_allows(stat_result, other_uid, other_gid)
        assert not ops_restore._mode_allows(
            stat_result, other_uid, other_gid, write=True
        )
        root_path = root
    assert not root_path.exists()


def test_mock_server_handles_client_disconnects_and_keeps_serving():
    server = drill.MockServer()
    errors: list[tuple] = []
    server.server.handle_error = lambda *args: errors.append(args)
    try:
        server.health_delay = 0.25
        with pytest.raises((urllib.error.URLError, TimeoutError)):
            urllib.request.urlopen(
                f"{server.base_url}/healthz", timeout=0.05
            ).read()
        time.sleep(0.35)
        server.health_delay = 0.0
        with urllib.request.urlopen(
            f"{server.base_url}/healthz", timeout=2
        ) as response:
            assert response.status == 200

        port = int(server.base_url.rsplit(":", 1)[1])
        connection = socket.create_connection(("127.0.0.1", port), timeout=2)
        connection.sendall(
            b"POST /alert HTTP/1.0\r\nContent-Length: 50\r\n\r\n{"
        )
        connection.setsockopt(
            socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
        )
        connection.close()
        time.sleep(0.2)
        assert errors == []
    finally:
        server.close()


def test_backup_restore_drill_target_and_parents_are_accessible(
    tmp_path,
):
    old_umask = os.umask(0o077)
    try:
        with drill._isolated_drill_root() as root:
            backup_root = root / "backup"
            report = drill._run_backup_restore_drill(backup_root)
            assert report["backup_script_ok"] is True
            assert report["integrity"] == "ok"
            assert report["restored_state_matches"] is True
            assert report["restore_failure_rejected"] is True

            target = (
                backup_root / "backup-drill-restore" / "pocket48.sqlite3"
            )
            assert target.is_file()
            fake_uid = 1 if os.getuid() != 1 else 2
            fake_gid = 1 if os.getgid() != 1 else 2
            for directory in (root, backup_root, target.parent):
                stat_result = directory.stat()
                assert stat_result.st_mode & 0o777 == (
                    drill.ISOLATED_TRAVERSABLE_DIR_MODE
                )
                assert ops_restore._mode_allows(
                    stat_result, fake_uid, fake_gid, execute=True
                )
                assert not ops_restore._mode_allows(
                    stat_result, fake_uid, fake_gid
                )

            service_uid, service_gid = drill._service_identity()
            if (
                os.geteuid() == 0
                and service_uid is not None
                and service_gid is not None
            ):
                expected_uid, expected_gid = service_uid, service_gid
            else:
                expected_uid, expected_gid = os.getuid(), os.getgid()
            assert ops_restore._permission_ok(
                target, expected_uid, expected_gid, write=True
            )
            root_path = root
        assert not root_path.exists()
    finally:
        os.umask(old_umask)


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
    old_umask = os.umask(0o077)
    try:
        assert drill.main(["--output", str(output)]) == 0
    finally:
        os.umask(old_umask)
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
    _assert_all_drill_scenarios(report)
