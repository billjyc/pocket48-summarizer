from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

from pocket48_summarizer import ops_monitor, ops_preflight, ops_profile  # noqa: E402
from pocket48_summarizer.db import Database  # noqa: E402

SHA = "a" * 40
SHA2 = "b" * 40


def _prepare_install_env_dir(env_dir: Path) -> None:
    """Create the mapped ENV_DIR with installer-compatible permissions."""
    env_dir.mkdir(parents=True)
    service_gid = None
    if os.geteuid() == 0:
        try:
            import grp
            import pwd

            pwd.getpwnam("pocket48")
            service_gid = grp.getgrnam("pocket48").gr_gid
        except KeyError:
            service_gid = None
    if service_gid is not None:
        os.chown(env_dir, 0, service_gid)
        env_dir.chmod(0o750)
    else:
        env_dir.chmod(0o755)


def _isolated_identity_args() -> list[str]:
    if os.geteuid() == 0:
        return []
    identity = "pocket48-drill-isolated"
    return ["--service-user", identity, "--service-group", identity]


class HealthServer:
    def __init__(self, release: str = SHA):
        self.release = release
        self.worker_enabled = False
        self.payload = None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                body = (
                    json.dumps(outer.payload).encode()
                    if outer.payload is not None
                    else json.dumps(
                        {
                            "status": "ok",
                            "release": outer.release,
                            "worker_enabled": outer.worker_enabled,
                            "missing_configuration": [],
                        },
                        separators=(",", ":"),
                    ).encode()
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/healthz"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def make_release(path: Path, *, binaries=("pocket48-summarizer", "pocket48-worker", "pocket48-ops-monitor")) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / ".venv" / "bin").mkdir(parents=True, exist_ok=True)
    for name in binaries:
        binary = path / ".venv" / "bin" / name
        binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        binary.chmod(0o755)
    (path / "scripts").mkdir(exist_ok=True)
    (path / "scripts" / "ops_deadman.py").write_text("# stub\n", encoding="utf-8")
    migrations = path / "src" / "pocket48_summarizer" / "migrations"
    migrations.mkdir(parents=True, exist_ok=True)
    for migration in (ROOT / "src" / "pocket48_summarizer" / "migrations").glob("*.sql"):
        shutil.copyfile(migration, migrations / migration.name)
    return path


def make_systemctl(
    path: Path,
    *,
    api: dict[str, str],
    worker: dict[str, str],
    log: Path | None = None,
) -> Path:
    def block(props: dict[str, str]) -> str:
        lines = []
        for key, value in props.items():
            lines.append(f"{key}={value}")
        return "\\n".join(lines) + "\\n"

    script = (
        "#!/bin/sh\n"
        + (f"echo \"$*\" >> '{log}'\n" if log else "")
        + 'case "$1" in\n'
        + "  show)\n"
        + '    case "$*" in\n'
        + f"      *pocket48-mobile-api.service*) printf '%b' '{block(api)}' ;;\n"
        + f"      *pocket48-mobile-worker.service*) printf '%b' '{block(worker)}' ;;\n"
        + "      *) exit 1 ;;\n"
        + "    esac ;;\n"
        + "  *)\n"
        + "    exit 0 ;;\n"
        + "esac\n"
    )
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


def active_props(release: Path, binary: str, pid: int = 123) -> dict[str, str]:
    exec_path = str(release / ".venv" / "bin" / binary)
    return {
        "LoadState": "loaded",
        "ActiveState": "active",
        "SubState": "running",
        "MainPID": str(pid),
        "ExecStart": f"{{ path={exec_path} ; argv[]={exec_path} ; ignore_errors=no ; }}",
        "WorkingDirectory": str(release),
        "DropInPaths": "",
    }


def stopped_props() -> dict[str, str]:
    return {
        "LoadState": "loaded",
        "ActiveState": "inactive",
        "SubState": "dead",
        "MainPID": "0",
        "ExecStart": "",
        "WorkingDirectory": "",
        "DropInPaths": "",
    }


def write_backup(backup_dir: Path, finished_ms: int | None = None) -> None:
    backup_dir.mkdir(parents=True, exist_ok=True)
    data = b"b" * 64
    (backup_dir / "pocket48-20270101T000000Z.sqlite3").write_bytes(data)
    (backup_dir / "last-success.json").write_text(
        json.dumps(
            {
                "finished_ms": (
                    finished_ms
                    if finished_ms is not None
                    else int(time.time() * 1000)
                ),
                "filename": "pocket48-20270101T000000Z.sqlite3",
                "size_bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "integrity": "ok",
            }
        ),
        encoding="utf-8",
    )


def test_mobile_profile_derives_database_and_release_not_guessed(tmp_path):
    with pytest.raises(ValueError):
        ops_profile.get_profile("unknown")
    data_dir = tmp_path / "mobile-data"
    app_env = tmp_path / "app.env"
    app_env.write_text(
        f"DATA_DIR={data_dir}\nDATABASE_NAME=real-mobile.sqlite3\n"
        "MOBILE_ANALYSIS_ENABLED=false\n",
        encoding="utf-8",
    )
    env = {
        "OPS_DEPLOY_PROFILE": "mobile",
        "OPS_APP_ENV_FILE": str(app_env),
        "OPS_HEALTH_URL": "http://127.0.0.1:1/healthz",
        "OPS_METRICS_URL": "",
        "OPS_STATE_DIR": str(tmp_path / "state"),
    }
    config = ops_monitor.load_config(env)
    assert config.database_path == str(data_dir / "real-mobile.sqlite3")
    assert config.database_source == "app_env"
    assert config.api_unit == "pocket48-mobile-api.service"
    assert config.worker_unit == "pocket48-mobile-worker.service"
    assert config.backup_dir == "/var/backups/pocket48-mobile"
    assert config.runtime_dir if hasattr(config, "runtime_dir") else True

    broken_env = dict(env)
    broken_env["OPS_APP_ENV_FILE"] = str(tmp_path / "missing.env")
    with pytest.raises(ops_monitor.ConfigError, match="database path unknown"):
        ops_monitor.load_config(broken_env)

    legacy_db, source = ops_profile.resolve_database_path(
        ops_profile.LEGACY_PROFILE, process_env={}
    )
    assert legacy_db == "/var/lib/pocket48-summarizer/pocket48.sqlite3"
    assert source == "profile_default"

    release = tmp_path / "releases" / SHA
    release.mkdir(parents=True)
    info = {
        "available": True,
        "working_directory": str(release),
        "exec_path": str(release / ".venv" / "bin" / "pocket48-summarizer"),
        "exec_start": "",
    }
    resolved = ops_profile.resolve_release(
        ops_profile.MOBILE_PROFILE, systemd_info=info
    )
    assert resolved["release_dir"] == str(release)
    assert resolved["version"] == SHA
    assert resolved["source"] == "systemd"

    link = tmp_path / "current"
    link.symlink_to(release)
    linked = ops_profile.resolve_release(
        ops_profile.MOBILE_PROFILE, explicit_link=str(link)
    )
    assert linked["release_dir"] == str(release.resolve())
    assert linked["version"] == SHA


def test_mobile_monitor_recognizes_independent_worker_without_legacy_slots(
    tmp_path,
):
    server = HealthServer()
    try:
        root = tmp_path / "mobile"
        release = make_release(root / "opt" / "pocket48-mobile" / "releases" / SHA)
        data_dir = root / "var" / "lib" / "pocket48-mobile"
        data_dir.mkdir(parents=True)
        Database(data_dir / "actual.sqlite3").initialize()
        with sqlite3.connect(data_dir / "actual.sqlite3") as connection:
            connection.execute(
                "INSERT INTO mobile_budget(id,currency,limit_micros,spent_micros,"
                "reserved_micros,unknown_micros,guard_state,pricing_version,updated_ms)"
                " VALUES(1,'CNY',5000000,0,0,0,'ok','cn-2026-12',1)"
            )
            connection.commit()
        app_env = root / "etc" / "pocket48-mobile" / "app.env"
        app_env.parent.mkdir(parents=True)
        app_env.write_text(
            f"DATA_DIR={data_dir}\nDATABASE_NAME=actual.sqlite3\n",
            encoding="utf-8",
        )
        runtime = root / "run" / "pocket48-mobile"
        runtime.mkdir(parents=True)
        now_ms = 1_800_000_000_000
        (runtime / "mobile-worker-heartbeat").write_text(
            json.dumps({"updated_ms": now_ms, "pid": 1}), encoding="utf-8"
        )
        (runtime / "mobile-worker-ready").write_text(str(release), encoding="utf-8")
        backup_dir = root / "backups"
        write_backup(backup_dir, now_ms)
        meminfo = tmp_path / "meminfo"
        meminfo.write_text("MemAvailable: 2000000 kB\n", encoding="utf-8")
        vmstat = tmp_path / "vmstat"
        vmstat.write_text("oom_kill 0\n", encoding="utf-8")
        proc_root = tmp_path / "proc"
        proc_root.mkdir()
        systemctl = make_systemctl(
            tmp_path / "systemctl",
            api=active_props(release, "pocket48-summarizer", 111),
            worker=active_props(release, "pocket48-worker", 222),
        )
        env = {
            "OPS_DEPLOY_PROFILE": "mobile",
            "OPS_APP_ENV_FILE": str(app_env),
            "OPS_HEALTH_URL": server.url,
            "OPS_METRICS_URL": "",
            "OPS_WORKER_UNIT": "pocket48-mobile-worker.service",
            "OPS_API_UNIT": "pocket48-mobile-api.service",
            "OPS_SYSTEMCTL_BIN": str(systemctl),
            "OPS_RUNTIME_DIR": str(runtime),
            "OPS_BACKUP_DIR": str(backup_dir),
            "OPS_STATE_DIR": str(tmp_path / "state"),
            "OPS_MEMINFO_PATH": str(meminfo),
            "OPS_VMSTAT_PATH": str(vmstat),
            "OPS_PROC_ROOT": str(proc_root),
            "OPS_DISK_USAGE_THRESHOLD_PERCENT": "99.99",
            "OPS_DISK_MIN_FREE_BYTES": "1",
            "OPS_ALERT_WEBHOOK_URL": "",
        }
        config = ops_monitor.load_config(env)
        assert config.database_path == str(data_dir / "actual.sqlite3")
        monitor = ops_monitor.OpsMonitor(config, clock_ms=lambda: now_ms)
        summary = monitor.run_once()
        assert summary["active"] == {}
        assert summary["network_requests"] >= 1

        # Only Worker stops: API remains healthy, no legacy slot/Caddy check.
        make_systemctl(
            tmp_path / "systemctl",
            api=active_props(release, "pocket48-summarizer", 111),
            worker=stopped_props(),
        )
        summary = monitor.run_once()
        assert summary["active"] == {"worker_unhealthy": "P1"}

        # Restore worker, then make API report worker_enabled=true mismatch.
        make_systemctl(
            tmp_path / "systemctl",
            api=active_props(release, "pocket48-summarizer", 111),
            worker=active_props(release, "pocket48-worker", 222),
        )
        server.worker_enabled = True
        summary = monitor.run_once()
        assert "api_worker_role_mismatch" in summary["active"]
        server.worker_enabled = False

        # API unit down but independent Worker alive: API service alert only.
        make_systemctl(
            tmp_path / "systemctl",
            api=stopped_props(),
            worker=active_props(release, "pocket48-worker", 222),
        )
        summary = monitor.run_once()
        assert "api_service_unhealthy" in summary["active"]
        assert "worker_unhealthy" not in summary["active"]
    finally:
        server.close()


def test_preflight_isolated_mobile_layout_and_failure_gates(tmp_path):
    server = HealthServer()
    try:
        root = tmp_path / "mobile"
        release = make_release(root / "releases" / SHA)
        venv = root / "mobile-venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "pocket48-summarizer").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        data_dir = root / "data"
        data_dir.mkdir(parents=True)
        db = data_dir / "pocket48.sqlite3"
        Database(db).initialize()
        app_env = root / "app.env"
        app_env.write_text(
            "\n".join(
                [
                    f"DATA_DIR={data_dir}",
                    "DATABASE_NAME=pocket48.sqlite3",
                    "MOBILE_ANALYSIS_ENABLED=false",
                    "MOBILE_HIGHLIGHTS_ENABLED=false",
                    "MOBILE_HIGHLIGHT_REANALYSIS_ENABLED=false",
                    "MOBILE_UPLOAD_ONLY_ENABLED=true",
                    "MOBILE_SINGLE_JOB_GATE_ENABLED=true",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        runtime = root / "run"
        runtime.mkdir()
        (runtime / "mobile-worker-heartbeat").write_text(
            json.dumps({"updated_ms": int(time.time() * 1000), "pid": 1}),
            encoding="utf-8",
        )
        backup_dir = root / "backups"
        write_backup(backup_dir)
        import shutil as _shutil

        if _shutil.which("openssl") is None:
            pytest.skip("openssl required")
        cert = root / "cert.pem"
        key = root / "key.pem"
        result = subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(key), "-out", str(cert), "-days", "60",
                "-subj", "/CN=api.snh48stats.top",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0
        nginx = root / "pocket48-api.conf"
        nginx.write_text(
            "server {\n"
            "  server_name api.snh48stats.top;\n"
            f"  ssl_certificate {cert};\n"
            "}\n",
            encoding="utf-8",
        )
        systemctl = make_systemctl(
            root / "systemctl",
            api=active_props(release, "pocket48-summarizer", 111),
            worker=active_props(release, "pocket48-worker", 222),
        )
        params = dict(
            mode="preflight",
            profile_name="mobile",
            app_env_file=str(app_env),
            health_url=server.url,
            expected_release=SHA,
            runtime_dir=str(runtime),
            backup_dir=str(backup_dir),
            nginx_conf=str(nginx),
            systemctl_bin=str(systemctl),
            domain="api.snh48stats.top",
            venv_dir=str(venv),
        )
        ok = ops_preflight.run_checks(**params)
        assert ok["status"] == "ok", ok
        assert ok["release"]["version"] == SHA
        assert ok["services"]["api"]["state"] == "active"
        assert ok["services"]["worker"]["state"] == "active"
        assert ok["nginx"]["cert_status"] == "ok"
        assert ok["paid_gates"]["status"] == "ok"
        assert ok["external_watchdog"] == "not_configured_pending_authorization"

        paid = app_env.read_text(encoding="utf-8").replace(
            "MOBILE_ANALYSIS_ENABLED=false", "MOBILE_ANALYSIS_ENABLED=true"
        )
        app_env.write_text(paid, encoding="utf-8")
        failed = ops_preflight.run_checks(**params)
        assert failed["status"] == "failed"
        assert "paid_gate_enabled:MOBILE_ANALYSIS_ENABLED" in failed["errors"]

        app_env.write_text(
            paid.replace(
                "MOBILE_ANALYSIS_ENABLED=true", "MOBILE_ANALYSIS_ENABLED=false"
            ),
            encoding="utf-8",
        )
        post = dict(params, mode="post-deploy")
        (runtime / "mobile-worker-heartbeat").unlink()
        post_failed = ops_preflight.run_checks(**post)
        assert "worker_heartbeat_missing" in post_failed["errors"]
        pre_warn = ops_preflight.run_checks(**params)
        assert "worker_heartbeat_missing" in pre_warn["warnings"]

        # Health with worker_enabled=true fails role contract.
        server.worker_enabled = True
        role_failed = ops_preflight.run_checks(**params)
        assert "api_worker_enabled_not_false" in role_failed["errors"]
        server.worker_enabled = False

        # Expiring certificate produces warning.
        expiring_cert = root / "soon.pem"
        expiring_key = root / "soon.key"
        result = subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(expiring_key), "-out", str(expiring_cert),
                "-days", "10", "-subj", "/CN=api.snh48stats.top",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0
        nginx.write_text(
            "server {\n"
            "  server_name api.snh48stats.top;\n"
            f"  ssl_certificate {expiring_cert};\n"
            "}\n",
            encoding="utf-8",
        )
        expiring = ops_preflight.run_checks(**params)
        assert "nginx_cert_expiring_soon" in expiring["warnings"]
    finally:
        server.close()


def test_install_mobile_ops_isolated_idempotent_and_rollback(tmp_path):
    root = tmp_path / "root"
    app_env = root / "etc" / "pocket48-mobile" / "app.env"
    _prepare_install_env_dir(app_env.parent)
    app_env.write_text("DATA_DIR=/var/lib/pocket48-mobile\nDATABASE_NAME=db.sqlite3\n", encoding="utf-8")
    release1 = make_release(root / "opt" / "pocket48-mobile" / "releases" / SHA)
    release2 = make_release(root / "opt" / "pocket48-mobile" / "releases" / SHA2)
    mobile_venv = root / "opt" / "pocket48-mobile" / ".venv"
    (mobile_venv / "bin").mkdir(parents=True)
    for name in ("pocket48-ops-monitor", "python"):
        binary = mobile_venv / "bin" / name
        binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        binary.chmod(0o755)
    nginx = root / "etc" / "nginx" / "conf.d" / "pocket48-api.conf"
    nginx.parent.mkdir(parents=True)
    nginx.write_text("# nginx untouched\n", encoding="utf-8")
    api_unit = root / "etc" / "systemd" / "system" / "pocket48-mobile-api.service"
    api_unit.parent.mkdir(parents=True)
    api_unit.write_text("# api unit untouched\n", encoding="utf-8")
    existing_unit = root / "etc" / "systemd" / "system" / "pocket48-ops-monitor-mobile.service"
    existing_unit.write_text("# old ops unit\n", encoding="utf-8")
    systemctl = make_systemctl(
        root / "systemctl",
        api=active_props(release1, "pocket48-summarizer", 111),
        worker=active_props(release1, "pocket48-worker", 222),
    )
    base = [
        sys.executable,
        str(ROOT / "scripts" / "install_mobile_ops.py"),
        "--root",
        str(root),
        "--systemctl-bin",
        str(systemctl),
        "--json",
        *_isolated_identity_args(),
    ]
    dry = subprocess.run(base + ["--dry-run"], capture_output=True, text=True)
    assert dry.returncode == 0, dry.stderr
    assert json.loads(dry.stdout)["status"] == "dry-run"
    assert not (root / "etc" / "pocket48-mobile" / "ops-monitor.env").exists()
    assert existing_unit.read_text(encoding="utf-8") == "# old ops unit\n"

    installed = subprocess.run(base, capture_output=True, text=True)
    assert installed.returncode == 0, installed.stderr
    payload = json.loads(installed.stdout)
    assert payload["status"] == "installed"
    assert payload["release_version"] == SHA
    rendered = existing_unit.read_text(encoding="utf-8")
    assert f"ExecStart={mobile_venv}/bin/pocket48-ops-monitor" in rendered
    deadman_unit = (root / "etc" / "systemd" / "system" / "pocket48-ops-deadman-mobile.service").read_text(encoding="utf-8")
    assert f"ExecStart={mobile_venv}/bin/python {release1}/scripts/ops_deadman.py" in deadman_unit
    assert not (root / "etc" / "pocket48-mobile").joinpath("ops-monitor.env").read_text(encoding="utf-8").count("SECRET")
    assert (root / "usr" / "local" / "lib" / "pocket48-mobile" / "backup-sqlite.sh").exists()
    assert (root / "usr" / "local" / "lib" / "pocket48-mobile" / "backup_sqlite.py").exists()
    assert (root / "etc" / "systemd" / "system" / "pocket48-ops-deadman-mobile.service").exists()
    assert (root / "etc" / "systemd" / "system" / "pocket48-mobile-backup.timer").exists()
    assert nginx.read_text(encoding="utf-8") == "# nginx untouched\n"
    assert api_unit.read_text(encoding="utf-8") == "# api unit untouched\n"
    backup_dir = Path(payload["backup_dir"])
    assert (backup_dir / "manifest.json").exists()

    again = subprocess.run(base, capture_output=True, text=True)
    assert again.returncode == 0, again.stderr
    assert json.loads(again.stdout)["status"] == "unchanged"

    mismatch = subprocess.run(base + ["--expected-release", SHA2], capture_output=True, text=True)
    assert mismatch.returncode != 0

    # Upgrade to second release re-renders unit and backs up old content.
    make_systemctl(
        root / "systemctl",
        api=active_props(release2, "pocket48-summarizer", 111),
        worker=active_props(release2, "pocket48-worker", 222),
    )
    upgrade = subprocess.run(base, capture_output=True, text=True)
    assert upgrade.returncode == 0, upgrade.stderr
    upgrade_payload = json.loads(upgrade.stdout)
    assert upgrade_payload["status"] == "installed"
    assert f"WorkingDirectory={release2}" in existing_unit.read_text(encoding="utf-8")

    rolled = subprocess.run(base + ["--rollback", upgrade_payload["backup_dir"]], capture_output=True, text=True)
    assert rolled.returncode == 0, rolled.stderr
    assert json.loads(rolled.stdout)["status"] == "rolled_back"
    assert f"WorkingDirectory={release1}" in existing_unit.read_text(encoding="utf-8")

    uninstalled = subprocess.run(base + ["--uninstall"], capture_output=True, text=True)
    assert uninstalled.returncode == 0, uninstalled.stderr
    assert not existing_unit.exists()
    assert not (root / "etc" / "systemd" / "system" / "pocket48-mobile-backup.timer").exists()
    assert (root / "etc" / "pocket48-mobile" / "ops-monitor.env").exists()
    assert nginx.read_text(encoding="utf-8") == "# nginx untouched\n"
    assert api_unit.read_text(encoding="utf-8") == "# api unit untouched\n"


def test_rollback_mobile_release_isolated_preserves_db_and_restores_on_failure(
    tmp_path,
):
    server = HealthServer()
    try:
        root = tmp_path / "root"
        old_release = make_release(
            root / "opt" / "pocket48-mobile" / "releases" / SHA,
            binaries=("pocket48-summarizer", "pocket48-worker"),
        )
        new_release = make_release(
            root / "opt" / "pocket48-mobile" / "releases" / SHA2,
            binaries=("pocket48-summarizer", "pocket48-worker"),
        )
        app_env = root / "etc" / "pocket48-mobile" / "app.env"
        app_env.parent.mkdir(parents=True)
        app_env.write_text(
            "DATA_DIR=/var/lib/pocket48-mobile\nDATABASE_NAME=pocket48.sqlite3\n",
            encoding="utf-8",
        )
        data_dir = root / "var" / "lib" / "pocket48-mobile"
        data_dir.mkdir(parents=True)
        db = data_dir / "pocket48.sqlite3"
        Database(db).initialize()
        with sqlite3.connect(db) as connection:
            connection.execute(
                "INSERT INTO mobile_budget(id,currency,limit_micros,spent_micros,"
                "reserved_micros,unknown_micros,guard_state,pricing_version,updated_ms)"
                " VALUES(1,'CNY',5000000,100,200,300,'ok','cn-2026-12',1)"
            )
            connection.commit()
        gate = data_dir / "restore-safety-gate.json"
        gate.write_text('{"reason":"existing"}', encoding="utf-8")
        db_hash = hashlib.sha256(db.read_bytes()).hexdigest()
        gate_hash = hashlib.sha256(gate.read_bytes()).hexdigest()
        api_dropin_dir = root / "etc" / "systemd" / "system" / "pocket48-mobile-api.service.d"
        worker_dropin_dir = root / "etc" / "systemd" / "system" / "pocket48-mobile-worker.service.d"
        api_dropin_dir.mkdir(parents=True)
        worker_dropin_dir.mkdir(parents=True)
        (api_dropin_dir / "10-base.conf").write_text("# api base\n", encoding="utf-8")
        (worker_dropin_dir / "10-base.conf").write_text("# worker base\n", encoding="utf-8")
        (api_dropin_dir / "zz-pocket48-release-path.conf").write_text(
            "# previous override\n", encoding="utf-8"
        )
        log = tmp_path / "systemctl.log"
        systemctl = make_systemctl(
            root / "systemctl",
            api=active_props(old_release, "pocket48-summarizer", 111),
            worker=active_props(old_release, "pocket48-worker", 222),
            log=log,
        )
        server.release = SHA2
        command = [
            sys.executable,
            str(ROOT / "scripts" / "rollback_mobile_release.py"),
            "--root",
            str(root),
            "--target-release",
            str(new_release),
            "--health-url",
            server.url,
            "--systemctl-bin",
            str(systemctl),
            "--confirm",
            "--json",
        ]
        result = subprocess.run(command, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr + result.stdout
        payload = json.loads(result.stdout)
        assert payload["status"] == "rolled_back"
        assert payload["database_unchanged"] is True
        assert payload["safety_gate_unchanged"] is True
        assert hashlib.sha256(db.read_bytes()).hexdigest() == db_hash
        assert hashlib.sha256(gate.read_bytes()).hexdigest() == gate_hash
        api_dropin = api_dropin_dir / "zz-pocket48-release-path.conf"
        worker_dropin = worker_dropin_dir / "zz-pocket48-release-path.conf"
        assert f"WorkingDirectory={new_release}" in api_dropin.read_text(encoding="utf-8")
        assert f"ExecStart={new_release}/.venv/bin/pocket48-summarizer" in api_dropin.read_text(encoding="utf-8")
        assert f"ExecStart={new_release}/.venv/bin/pocket48-worker" in worker_dropin.read_text(encoding="utf-8")
        assert (api_dropin_dir / "10-base.conf").read_text(encoding="utf-8") == "# api base\n"
        log_text = log.read_text(encoding="utf-8")
        assert "daemon-reload" in log_text
        assert "restart pocket48-mobile-api.service pocket48-mobile-worker.service" in log_text

        # Health reports wrong release after restart -> restore the drop-in
        # content that existed before this rollback attempt.
        api_dropin.write_text("# before-failed-attempt\n", encoding="utf-8")
        server.release = SHA
        failed = subprocess.run(command, capture_output=True, text=True)
        assert failed.returncode == 1
        failed_payload = json.loads(failed.stdout)
        assert failed_payload["status"] == "failed_rollback_restored"
        assert api_dropin.read_text(encoding="utf-8") == "# before-failed-attempt\n"
        assert hashlib.sha256(db.read_bytes()).hexdigest() == db_hash

        # Schema newer than target release refuses application rollback.
        with sqlite3.connect(db) as connection:
            connection.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES('999_future.sql', datetime('now'))"
            )
            connection.commit()
        server.release = SHA2
        incompatible = subprocess.run(command, capture_output=True, text=True)
        assert incompatible.returncode == 1
        incompatible_payload = json.loads(incompatible.stdout)
        assert "incompatible" in incompatible_payload["error"]
    finally:
        server.close()


def test_rollback_mobile_release_refuses_pre_046_and_preserves_forward_recovery_state(
    tmp_path,
):
    root = tmp_path / "root"
    target_release = make_release(
        root / "opt" / "pocket48-mobile" / "releases" / SHA,
        binaries=("pocket48-summarizer", "pocket48-worker"),
    )
    current_release = make_release(
        root / "opt" / "pocket48-mobile" / "releases" / SHA2,
        binaries=("pocket48-summarizer", "pocket48-worker"),
    )
    # Emulate the previous production release that predates Migration 046.
    (
        target_release
        / "src"
        / "pocket48_summarizer"
        / "migrations"
        / "046_mobile_authorization_grants.sql"
    ).unlink()
    app_env = root / "etc" / "pocket48-mobile" / "app.env"
    app_env.parent.mkdir(parents=True)
    app_env.write_text(
        "DATA_DIR=/var/lib/pocket48-mobile\nDATABASE_NAME=pocket48.sqlite3\n",
        encoding="utf-8",
    )
    data_dir = root / "var" / "lib" / "pocket48-mobile"
    data_dir.mkdir(parents=True)
    db = data_dir / "pocket48.sqlite3"
    Database(db).initialize()
    with sqlite3.connect(db) as connection:
        connection.execute(
            "UPDATE mobile_g4b_authorization SET state='consumed',job_id='job_old',"
            "owner_id='alice',claimed_ms=10,updated_ms=10 WHERE id=1"
        )
        connection.execute(
            "INSERT INTO mobile_budget(id,currency,limit_micros,spent_micros,"
            "reserved_micros,unknown_micros,guard_state,pricing_version,updated_ms)"
            " VALUES(1,'CNY',5000000,69455,0,0,'ok','cn-2026-12',10)"
        )
        connection.commit()
    gate = data_dir / "restore-safety-gate.json"
    gate.write_text('{"reason":"existing"}', encoding="utf-8")
    db_hash = hashlib.sha256(db.read_bytes()).hexdigest()
    gate_hash = hashlib.sha256(gate.read_bytes()).hexdigest()
    systemctl = make_systemctl(
        root / "systemctl",
        api=active_props(current_release, "pocket48-summarizer", 111),
        worker=active_props(current_release, "pocket48-worker", 222),
    )
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "rollback_mobile_release.py"),
            "--root",
            str(root),
            "--target-release",
            str(target_release),
            "--health-url",
            "http://127.0.0.1:1/healthz",
            "--systemctl-bin",
            str(systemctl),
            "--confirm",
            "--json",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    payload = json.loads(result.stdout)
    assert payload["status"] == "failed"
    assert "incompatible" in payload["error"]
    assert "Migration 046 cannot be reverted" in payload["error"]
    assert hashlib.sha256(db.read_bytes()).hexdigest() == db_hash
    assert hashlib.sha256(gate.read_bytes()).hexdigest() == gate_hash
    with sqlite3.connect(db) as connection:
        versions = {
            row[0]
            for row in connection.execute("SELECT version FROM schema_migrations")
        }
        assert "046_mobile_authorization_grants.sql" in versions
        legacy = connection.execute(
            "SELECT state,job_id FROM mobile_g4b_authorization WHERE id=1"
        ).fetchone()
        ledger = connection.execute(
            "SELECT limit_micros,spent_micros,guard_state FROM mobile_budget WHERE id=1"
        ).fetchone()
    assert legacy == ("consumed", "job_old")
    assert ledger == (5_000_000, 69_455, "ok")
