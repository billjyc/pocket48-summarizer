"""Security/transaction regression tests for RELEASE-03-FINAL-FIX.

Covers FIX-01..FIX-04 at two clearly separated levels:

- Mapped-root tests (``--root``) run on any host: they assert the planned
  ownership policy, on-disk modes, idempotency, transaction rollback and CLI
  behaviour without touching the host systemd instance.
- Real-ownership tests require ``root`` plus an existing ``pocket48`` account
  and are skipped elsewhere; they are the only tests that verify real UID/GID.

No test contacts the network, a paid provider or a production database.
"""

from __future__ import annotations

import ast
import configparser
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from pocket48_summarizer.db import Database

INSTALLER = ROOT / "scripts" / "install_mobile_ops.py"
CHECK_DEPLOY = ROOT / "scripts" / "check_mobile_deploy.py"
SHA = "a" * 40
SHA2 = "b" * 40
TIMERS = (
    "pocket48-ops-monitor-mobile.timer",
    "pocket48-ops-deadman-mobile.timer",
    "pocket48-mobile-backup.timer",
)
UNITS = (
    "pocket48-ops-monitor-mobile.service",
    "pocket48-ops-monitor-mobile.timer",
    "pocket48-ops-deadman-mobile.service",
    "pocket48-ops-deadman-mobile.timer",
    "pocket48-mobile-backup.service",
    "pocket48-mobile-backup.timer",
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def root_identity_ready() -> bool:
    if os.geteuid() != 0:
        return False
    try:
        import grp
        import pwd

        pwd.getpwnam("pocket48")
        grp.getgrnam("pocket48")
    except KeyError:
        return False
    return True


requires_real_root = pytest.mark.skipif(
    not root_identity_ready(),
    reason="needs root plus an existing pocket48 account (Linux container only)",
)


def _prepare_env_dir(env_dir: Path) -> None:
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
        # Non-root mapped-root tests cannot chown; keep it traversable.
        env_dir.chmod(0o755)


def make_layout(tmp_path: Path, *, sha: str = SHA) -> tuple[Path, Path, Path]:
    """Create a mapped production root with app.env and a release venv."""
    root = tmp_path / "root"
    _prepare_env_dir(root / "etc" / "pocket48-mobile")
    (root / "etc" / "pocket48-mobile" / "app.env").write_text(
        "DATA_DIR=/var/lib/pocket48-mobile\nDATABASE_NAME=db.sqlite3\n",
        encoding="utf-8",
    )
    (root / "etc" / "systemd" / "system").mkdir(parents=True)
    release = root / "opt" / "pocket48-mobile" / "releases" / sha
    (release / ".venv" / "bin").mkdir(parents=True)
    for name in (
        "python",
        "pocket48-summarizer",
        "pocket48-worker",
        "pocket48-ops-monitor",
    ):
        binary = release / ".venv" / "bin" / name
        binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        binary.chmod(0o755)
    (release / "scripts").mkdir()
    (release / "scripts" / "ops_deadman.py").write_text("# stub\n", encoding="utf-8")
    return root, release, root / "etc" / "pocket48-mobile" / "app.env"


def make_systemctl(
    tmp_path: Path,
    release: Path,
    *,
    state: dict[str, dict[str, bool]] | None = None,
    fail_enable: tuple[str, ...] = (),
    fail_start: tuple[str, ...] = (),
    fail_reload: bool = False,
) -> tuple[Path, Path, Path]:
    """Write a stateful fake systemctl script returning (script, log, state)."""
    script_path = tmp_path / "systemctl"
    log_path = tmp_path / "systemctl.log"
    state_path = tmp_path / "systemctl-state.json"
    state_path.write_text(json.dumps(state or {}), encoding="utf-8")
    log_path.write_text("", encoding="utf-8")
    script = f"""#!{sys.executable}
import json
import sys
from pathlib import Path

STATE = Path({str(state_path)!r})
LOG = Path({str(log_path)!r})
RELEASE = {str(release)!r}
FAIL_ENABLE = {list(fail_enable)!r}
FAIL_START = {list(fail_start)!r}
FAIL_RELOAD = {fail_reload!r}

args = sys.argv[1:]
with LOG.open("a", encoding="utf-8") as handle:
    handle.write(" ".join(args) + "\\n")


def load():
    try:
        data = json.loads(STATE.read_text())
    except (OSError, ValueError):
        data = {{}}
    return data if isinstance(data, dict) else {{}}


def save(data):
    STATE.write_text(json.dumps(data))


def entry(unit):
    return load().get(unit, {{"enabled": False, "active": False}})


cmd = args[0] if args else ""
unit = args[-1] if len(args) >= 2 else ""
if cmd == "show":
    if "pocket48-mobile-api.service" in unit:
        print("LoadState=loaded")
        print("ActiveState=active")
        print("SubState=running")
        print("MainPID=111")
        print(
            "ExecStart={{ path=" + RELEASE + "/.venv/bin/pocket48-summarizer ; "
            "argv[]=" + RELEASE + "/.venv/bin/pocket48-summarizer ; "
            "ignore_errors=no ; }}"
        )
        print("WorkingDirectory=" + RELEASE)
        print("DropInPaths=")
    elif "pocket48-mobile-worker.service" in unit:
        print("LoadState=loaded")
        print("ActiveState=active")
        print("SubState=running")
        print("MainPID=222")
        print(
            "ExecStart={{ path=" + RELEASE + "/.venv/bin/pocket48-worker ; "
            "argv[]=" + RELEASE + "/.venv/bin/pocket48-worker ; "
            "ignore_errors=no ; }}"
        )
        print("WorkingDirectory=" + RELEASE)
        print("DropInPaths=")
    else:
        print("LoadState=loaded")
    sys.exit(0)
if cmd == "is-enabled":
    sys.exit(0 if entry(unit)["enabled"] else 1)
if cmd == "is-active":
    sys.exit(0 if entry(unit)["active"] else 1)
if cmd == "enable":
    if unit in FAIL_ENABLE:
        sys.exit(1)
    data = load()
    data.setdefault(unit, {{"enabled": False, "active": False}})["enabled"] = True
    save(data)
    sys.exit(0)
if cmd == "start":
    if unit in FAIL_START:
        sys.exit(1)
    data = load()
    data.setdefault(unit, {{"enabled": False, "active": False}})["active"] = True
    save(data)
    sys.exit(0)
if cmd == "disable":
    data = load()
    data.setdefault(unit, {{"enabled": False, "active": False}})["enabled"] = False
    save(data)
    sys.exit(0)
if cmd == "stop":
    data = load()
    data.setdefault(unit, {{"enabled": False, "active": False}})["active"] = False
    save(data)
    sys.exit(0)
if cmd == "daemon-reload":
    sys.exit(1 if FAIL_RELOAD else 0)
sys.exit(0)
"""
    script_path.write_text(script, encoding="utf-8")
    script_path.chmod(0o755)
    return script_path, log_path, state_path


def run_installer(
    root: Path, systemctl: Path, *extra: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(INSTALLER),
            "--root",
            str(root),
            "--systemctl-bin",
            str(systemctl),
            "--json",
            *extra,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def unit_path(root: Path, unit: str) -> Path:
    return root / "etc" / "systemd" / "system" / unit


def install_tree(root: Path) -> dict[str, dict[str, int]]:
    tree: dict[str, dict[str, int]] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        st = path.stat()
        tree[str(path.relative_to(root))] = {
            "mtime_ns": st.st_mtime_ns,
            "mode": st.st_mode & 0o777,
        }
    return tree


class HealthServer:
    def __init__(self, release: str = SHA):
        self.release = release
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps(
                    {
                        "status": "ok",
                        "release": outer.release,
                        "worker_enabled": False,
                        "missing_configuration": [],
                    },
                    separators=(",", ":"),
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/healthz"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


# ---------------------------------------------------------------------------
# FIX-01: ownership and permission model
# ---------------------------------------------------------------------------


def test_t01_t02_systemd_and_scripts_are_not_service_writable(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl, "--dry-run")
    assert result.returncode == 0, result.stderr
    plan = json.loads(result.stdout)["plan"]
    owners = {entry["logical"]: entry["owner"] for entry in plan["files"]}
    for unit in UNITS:
        key = f"/etc/systemd/system/{unit}"
        assert owners[key] == "root:root", key
        assert (
            next(item["mode"] for item in plan["files"] if item["logical"] == key)
            == "0644"
        )
    for script in (
        "/usr/local/lib/pocket48-mobile/backup-sqlite.sh",
        "/usr/local/lib/pocket48-mobile/backup_sqlite.py",
    ):
        assert owners[script] == "root:root"
        assert (
            next(item["mode"] for item in plan["files"] if item["logical"] == script)
            == "0755"
        )

    installed = run_installer(root, systemctl)
    assert installed.returncode == 0, installed.stderr
    for unit in UNITS:
        st = unit_path(root, unit).stat()
        assert st.st_mode & 0o022 == 0, unit
    lib_dir = root / "usr" / "local" / "lib" / "pocket48-mobile"
    assert lib_dir.stat().st_mode & 0o777 == 0o755
    for script in lib_dir.iterdir():
        assert script.stat().st_mode & 0o777 == 0o755
        assert script.stat().st_mode & 0o022 == 0


@requires_real_root
def test_t01_real_root_ownership_is_enforced(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["ownership_enforced"] is True
    import grp
    import pwd

    service = (pwd.getpwnam("pocket48").pw_uid, grp.getgrnam("pocket48").gr_gid)
    for unit in UNITS:
        st = unit_path(root, unit).stat()
        assert (st.st_uid, st.st_gid) == (0, 0), unit
        assert st.st_mode & 0o777 == 0o644
    env_st = (root / "etc" / "pocket48-mobile" / "ops-monitor.env").stat()
    assert (env_st.st_uid, env_st.st_gid) == (0, service[1])
    assert env_st.st_mode & 0o777 == 0o640
    state_st = (root / "var" / "lib" / "pocket48-mobile" / "ops-monitor").stat()
    assert (state_st.st_uid, state_st.st_gid) == service
    assert state_st.st_mode & 0o777 == 0o750
    lib_dir = root / "usr" / "local" / "lib" / "pocket48-mobile"
    assert lib_dir.stat().st_uid == 0


@requires_real_root
def test_t02_service_owned_script_directory_is_refused(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    import pwd

    lib_dir = root / "usr" / "local" / "lib" / "pocket48-mobile"
    lib_dir.mkdir(parents=True)
    service_uid = pwd.getpwnam("pocket48").pw_uid
    os.chown(lib_dir, service_uid, -1)
    lib_dir.chmod(0o775)
    systemctl, _log, state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    assert result.returncode != 0
    assert "unsafe directory" in result.stderr
    assert json.loads(state.read_text(encoding="utf-8")) == {}


def test_fix01_group_writable_ancestor_chain_is_refused(tmp_path):
    """FIX-01: a group-writable ancestor above root-owned targets must fail.

    The service identity is simulated as ``root`` (the UID that owns trusted
    targets) with the current group standing in for ``pocket48``; the ancestor
    is owned by a different UID but group-writable for that service group.
    """
    import grp as _grp

    root, release, _app_env = make_layout(tmp_path)
    if os.geteuid() == 0 and root_identity_ready():
        service_user = "pocket48"
        service_group = "pocket48"
        ancestor_uid, ancestor_gid = 0, _grp.getgrnam("pocket48").gr_gid
    else:
        service_user = "root"
        service_group = _grp.getgrgid(os.getgid()).gr_name
        ancestor_uid, ancestor_gid = os.getuid(), os.getgid()
    ancestor = root / "usr" / "local" / "lib"
    ancestor.mkdir(parents=True)
    os.chown(ancestor, ancestor_uid, ancestor_gid)
    ancestor.chmod(0o775)
    sentinel = unit_path(root, "pocket48-ops-monitor-mobile.service")
    sentinel.write_text("# sentinel untouched\n", encoding="utf-8")
    systemctl, log, state = make_systemctl(tmp_path, release)
    result = run_installer(
        root,
        systemctl,
        "--service-user",
        service_user,
        "--service-group",
        service_group,
    )
    assert result.returncode != 0
    assert "unsafe directory" in result.stderr
    assert "group-writable" in result.stderr
    # Fails before any systemd interaction and without touching the target.
    assert log.read_text(encoding="utf-8") == ""
    assert sentinel.read_text(encoding="utf-8") == "# sentinel untouched\n"
    assert not (root / "etc" / "pocket48-mobile" / "ops-monitor.env").exists()
    assert not (root / "var" / "lib" / "pocket48-mobile").exists()
    assert json.loads(state.read_text(encoding="utf-8")) == {}

    # A safe ancestor mode installs successfully (default identity: the real
    # pocket48 account under root, unresolved elsewhere).
    ancestor.chmod(0o755)
    safe = run_installer(root, systemctl)
    assert safe.returncode == 0, safe.stderr
    assert json.loads(safe.stdout)["status"] == "installed"


@requires_real_root
def test_fix01_real_root_group_writable_ancestor_is_refused(tmp_path):
    import grp as _grp

    root, release, _app_env = make_layout(tmp_path)
    ancestor = root / "usr" / "local" / "lib"
    ancestor.mkdir(parents=True)
    os.chown(ancestor, 0, _grp.getgrnam("pocket48").gr_gid)
    ancestor.chmod(0o775)
    systemctl, log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    assert result.returncode != 0
    assert "unsafe directory" in result.stderr
    assert log.read_text(encoding="utf-8") == ""
    assert not (root / "usr" / "local" / "lib" / "pocket48-mobile").exists()


def test_t03_ops_env_is_group_readable_and_secret_safe(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    assert result.returncode == 0, result.stderr
    env_path = root / "etc" / "pocket48-mobile" / "ops-monitor.env"
    mode = env_path.stat().st_mode & 0o777
    assert mode == 0o640
    assert mode & 0o004 == 0
    text = env_path.read_text(encoding="utf-8")
    assert "OPS_METRICS_TOKEN=\n" in text
    assert "OPS_ALERT_WEBHOOK_TOKEN=\n" in text

    # A pre-existing over-permissive env file is repaired (mode only); its
    # operator content is preserved byte-for-byte.
    env_path.write_text("OPS_ALERT_OWNER=keep-me\n", encoding="utf-8")
    env_path.chmod(0o644)
    repaired = run_installer(root, systemctl)
    assert repaired.returncode == 0, repaired.stderr
    assert env_path.read_text(encoding="utf-8") == "OPS_ALERT_OWNER=keep-me\n"
    assert env_path.stat().st_mode & 0o777 == 0o640


def test_t04_state_directory_is_created_and_writable(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    assert result.returncode == 0, result.stderr
    state_dir = root / "var" / "lib" / "pocket48-mobile" / "ops-monitor"
    assert state_dir.is_dir()
    assert state_dir.stat().st_mode & 0o777 == 0o750
    assert state_dir.stat().st_mode & 0o002 == 0
    payload = json.loads(result.stdout)
    assert payload["verified"]["files"] == 9


def test_t05_existing_production_config_is_preserved(tmp_path):
    root, release, app_env = make_layout(tmp_path)
    env_path = root / "etc" / "pocket48-mobile" / "ops-monitor.env"
    env_path.write_text(
        "OPS_ALERT_OWNER=custom-owner\nOPS_METRICS_TOKEN=do-not-touch\n",
        encoding="utf-8",
    )
    app_before = app_env.read_bytes()
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    assert result.returncode == 0, result.stderr
    assert env_path.read_text(encoding="utf-8") == (
        "OPS_ALERT_OWNER=custom-owner\nOPS_METRICS_TOKEN=do-not-touch\n"
    )
    assert app_env.read_bytes() == app_before


# ---------------------------------------------------------------------------
# FIX-03: dry-run and idempotency
# ---------------------------------------------------------------------------


def test_t06_dry_run_has_no_side_effects(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    systemctl, log, state = make_systemctl(tmp_path, release)
    before = install_tree(root)
    result = run_installer(root, systemctl, "--dry-run", "--enable")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["status"] == "dry-run"
    assert {entry["logical"] for entry in payload["plan"]["files"]} >= {
        "/etc/systemd/system/pocket48-mobile-backup.timer",
        "/usr/local/lib/pocket48-mobile/backup-sqlite.sh",
        "/etc/pocket48-mobile/ops-monitor.env",
    }
    assert all(entry["owner"] for entry in payload["plan"]["files"]), payload["plan"][
        "files"
    ]
    assert len(payload["plan"]["timers"]) == 3
    assert install_tree(root) == before
    assert not (root / "var" / "lib" / "pocket48-mobile").exists()
    assert not (root / "var" / "backups" / "pocket48-mobile").exists()
    assert not (root / "usr" / "local" / "lib" / "pocket48-mobile").exists()
    log_text = log.read_text(encoding="utf-8")
    for forbidden in ("enable ", "start ", "daemon-reload", "disable ", "stop "):
        assert forbidden not in log_text
    assert json.loads(state.read_text(encoding="utf-8")) == {}


def test_t07_t17_first_install_uses_release_venv(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["status"] == "installed"
    assert payload["venv_dir"] == str(release / ".venv")
    monitor = unit_path(root, "pocket48-ops-monitor-mobile.service").read_text(
        encoding="utf-8"
    )
    assert f"ExecStart={release}/.venv/bin/pocket48-ops-monitor" in monitor
    deadman = unit_path(root, "pocket48-ops-deadman-mobile.service").read_text(
        encoding="utf-8"
    )
    assert (
        f"ExecStart={release}/.venv/bin/python {release}/scripts/ops_deadman.py"
        in deadman
    )
    # An explicit --venv-dir is honoured verbatim even for a release venv.
    explicit = run_installer(root, systemctl, "--venv-dir", str(release / ".venv"))
    assert explicit.returncode == 0, explicit.stderr
    assert json.loads(explicit.stdout)["venv_dir"] == str(release / ".venv")


def test_t08_reinstall_is_idempotent(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    first = run_installer(root, systemctl)
    assert first.returncode == 0, first.stderr
    tree = install_tree(root)
    backup_root = root / "var" / "backups" / "pocket48-mobile"
    backups = sorted(path.name for path in backup_root.iterdir())
    second = run_installer(root, systemctl)
    assert second.returncode == 0, second.stderr
    payload = json.loads(second.stdout)
    assert payload["status"] == "unchanged"
    assert payload["backup_dir"] is None
    assert install_tree(root) == tree
    daily = _sqlite_backup_dir(root)
    assert daily.is_dir()
    assert daily.stat().st_mode & 0o777 == 0o750
    assert sorted(path.name for path in backup_root.iterdir()) == backups


def test_t09_enable_runs_when_files_are_unchanged(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    systemctl, log, state = make_systemctl(tmp_path, release)
    first = run_installer(root, systemctl)
    assert first.returncode == 0, first.stderr
    log.write_text("", encoding="utf-8")
    second = run_installer(root, systemctl, "--enable")
    assert second.returncode == 0, second.stderr
    payload = json.loads(second.stdout)
    assert payload["status"] == "unchanged"
    assert sorted(payload["enabled"]) == sorted(TIMERS)
    log_text = log.read_text(encoding="utf-8")
    for unit in TIMERS:
        assert f"enable {unit}" in log_text
        assert f"start {unit}" in log_text
    states = json.loads(state.read_text(encoding="utf-8"))
    for unit in TIMERS:
        assert states[unit] == {"enabled": True, "active": True}
    # A third --enable is a no-op that reports nothing newly enabled.
    third = run_installer(root, systemctl, "--enable")
    assert third.returncode == 0, third.stderr
    assert json.loads(third.stdout)["enabled"] == []


# ---------------------------------------------------------------------------
# FIX-02: transactions, rollback and timer state
# ---------------------------------------------------------------------------


def test_t10_t11_failure_restores_files_modes_and_created_paths(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    existing_unit = unit_path(root, "pocket48-ops-monitor-mobile.service")
    existing_unit.write_text("# old ops unit\n", encoding="utf-8")
    existing_unit.chmod(0o600)
    systemctl, _log, _state = make_systemctl(
        tmp_path, release, fail_start=("pocket48-ops-monitor-mobile.timer",)
    )
    result = run_installer(root, systemctl, "--enable")
    assert result.returncode != 0
    assert existing_unit.read_text(encoding="utf-8") == "# old ops unit\n"
    assert existing_unit.stat().st_mode & 0o777 == 0o600
    for created in (
        "pocket48-ops-deadman-mobile.service",
        "pocket48-mobile-backup.timer",
    ):
        assert not unit_path(root, created).exists(), created
    assert not (root / "usr" / "local" / "lib" / "pocket48-mobile").exists()
    assert not (root / "var" / "lib" / "pocket48-mobile" / "ops-monitor").exists()
    assert not (root / "etc" / "pocket48-mobile" / "ops-monitor.env").exists()
    assert not _sqlite_backup_dir(root).exists()
    # The transaction recovery record under the root-only backup root is kept.
    assert _backup_root(root).is_dir()
    assert (root / "var" / "backups").stat().st_mode & 0o777 == 0o755
    payload = json.loads(result.stdout)
    assert payload["status"] == "failed_rolled_back"
    backup_dir = Path(payload["backup_dir"])
    assert backup_dir.is_dir()
    assert (backup_dir / "manifest.json").stat().st_mode & 0o777 == 0o600


def test_t12_partial_timer_failure_restores_timer_state(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    state = {
        "pocket48-ops-monitor-mobile.timer": {"enabled": True, "active": True},
        "pocket48-ops-deadman-mobile.timer": {"enabled": True, "active": False},
        "pocket48-mobile-backup.timer": {"enabled": False, "active": False},
    }
    systemctl, _log, state_path = make_systemctl(
        tmp_path,
        release,
        state=state,
        fail_start=("pocket48-mobile-backup.timer",),
    )
    result = run_installer(root, systemctl, "--enable")
    assert result.returncode != 0
    final = json.loads(state_path.read_text(encoding="utf-8"))
    assert final["pocket48-ops-monitor-mobile.timer"] == {
        "enabled": True,
        "active": True,
    }
    assert final["pocket48-ops-deadman-mobile.timer"] == {
        "enabled": True,
        "active": False,
    }
    assert final["pocket48-mobile-backup.timer"] == {
        "enabled": False,
        "active": False,
    }
    payload = json.loads(result.stdout)
    assert payload["status"] == "failed_rolled_back"


def test_fix02_rollback_restores_disabled_but_active_timer(tmp_path):
    """FIX-02: enabled=false + active=true must survive rollback unchanged."""
    root, release, _app_env = make_layout(tmp_path)
    initial = {
        "pocket48-ops-monitor-mobile.timer": {"enabled": False, "active": True},
        "pocket48-ops-deadman-mobile.timer": {"enabled": False, "active": False},
        "pocket48-mobile-backup.timer": {"enabled": False, "active": False},
    }
    systemctl, _log, state_path = make_systemctl(
        tmp_path,
        release,
        state=initial,
        fail_start=("pocket48-mobile-backup.timer",),
    )
    result = run_installer(root, systemctl, "--enable")
    assert result.returncode != 0
    assert json.loads(result.stdout)["status"] == "failed_rolled_back"
    final = json.loads(state_path.read_text(encoding="utf-8"))
    for unit, expected in initial.items():
        assert final[unit] == expected, (unit, final[unit])
    # Nothing created by this failed run may remain behind.
    assert not unit_path(root, "pocket48-ops-monitor-mobile.service").exists()


def test_t13_rollback_failure_reports_manual_recovery(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    existing_unit = unit_path(root, "pocket48-ops-monitor-mobile.service")
    existing_unit.write_text("# old ops unit\n", encoding="utf-8")
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    installed = run_installer(root, systemctl)
    assert installed.returncode == 0, installed.stderr
    payload = json.loads(installed.stdout)
    backup_dir = Path(payload["backup_dir"])
    for backup in (backup_dir / "files").rglob("*"):
        if backup.is_file():
            backup.unlink()
    rolled = run_installer(root, systemctl, "--rollback", str(backup_dir))
    assert rolled.returncode == 1
    report = json.loads(rolled.stdout)
    assert report["status"] == "rollback_failed"
    assert report["manual_recovery"]
    assert "FAIL" in rolled.stderr


def test_t14_unsafe_symlinks_are_rejected(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.conf"
    victim.write_text("untouched\n", encoding="utf-8")

    root, release, _app_env = make_layout(tmp_path)
    link = unit_path(root, "pocket48-mobile-backup.timer")
    link.symlink_to(victim)
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    assert result.returncode != 0
    assert "symbolic link" in result.stderr
    assert victim.read_text(encoding="utf-8") == "untouched\n"

    root2, release2, _ = make_layout(tmp_path / "second")
    lib_parent = root2 / "usr" / "local"
    lib_parent.mkdir(parents=True)
    (root2 / "usr" / "local" / "lib").symlink_to(outside)
    systemctl2, _log2, _state2 = make_systemctl(tmp_path / "second", release2)
    second = run_installer(root2, systemctl2)
    assert second.returncode != 0
    assert "symbolic link" in second.stderr
    assert not (outside / "pocket48-mobile").exists()


# ---------------------------------------------------------------------------
# FIX-04: deployment check CLI argument forwarding
# ---------------------------------------------------------------------------


def _preflight_layout(tmp_path: Path) -> tuple[Path, Path, Path, str]:
    root, release, app_env = make_layout(tmp_path)
    data_dir = root / "var" / "lib" / "pocket48-mobile"
    data_dir.mkdir(parents=True)
    app_env.write_text(
        f"DATA_DIR={data_dir}\nDATABASE_NAME=db.sqlite3\n", encoding="utf-8"
    )
    Database(data_dir / "db.sqlite3").initialize()
    runtime = root / "run" / "pocket48-mobile"
    runtime.mkdir(parents=True)
    (runtime / "mobile-worker-heartbeat").write_text(
        json.dumps({"updated_ms": int(time.time() * 1000), "pid": 1}),
        encoding="utf-8",
    )
    backups = root / "var" / "backups" / "pocket48-mobile"
    backups.mkdir(parents=True)
    payload = b"backup"
    (backups / "pocket48-20270101T000000Z.sqlite3").write_bytes(payload)
    (backups / "last-success.json").write_text(
        json.dumps(
            {
                "finished_ms": int(time.time() * 1000),
                "filename": "pocket48-20270101T000000Z.sqlite3",
                "size_bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
                "integrity": "ok",
            }
        ),
        encoding="utf-8",
    )
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    return root, release, app_env, str(systemctl)


def test_t15_cli_arguments_are_forwarded_to_preflight(tmp_path):
    root, release, app_env, systemctl = _preflight_layout(tmp_path)
    server = HealthServer()
    try:
        command = [
            sys.executable,
            str(CHECK_DEPLOY),
            "--expected-release",
            SHA2,
            "--venv-dir",
            str(release / ".venv"),
            "--app-env",
            str(app_env),
            "--health-url",
            server.url,
            "--systemctl-bin",
            systemctl,
            "--runtime-dir",
            str(root / "run" / "pocket48-mobile"),
            "--backup-dir",
            str(root / "var" / "backups" / "pocket48-mobile"),
            "--nginx-conf",
            str(tmp_path / "missing-nginx.conf"),
            "--json",
        ]
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        assert result.returncode == 1, result.stderr
        payload = json.loads(result.stdout)
        assert payload["mode"] == "post-deploy"
        assert payload["app_env_file"] == str(app_env)
        assert payload["health"]["url"] == server.url
        assert payload["release"]["venv_dir"] == str(release / ".venv")
        assert "release_version_mismatch" in payload["errors"]
    finally:
        server.close()


def test_t16_wrong_release_and_venv_fail(tmp_path):
    root, release, app_env, systemctl = _preflight_layout(tmp_path)
    server = HealthServer()
    try:
        base = [
            sys.executable,
            str(CHECK_DEPLOY),
            "--expected-release",
            SHA,
            "--app-env",
            str(app_env),
            "--health-url",
            server.url,
            "--systemctl-bin",
            systemctl,
            "--runtime-dir",
            str(root / "run" / "pocket48-mobile"),
            "--backup-dir",
            str(root / "var" / "backups" / "pocket48-mobile"),
            "--nginx-conf",
            str(tmp_path / "missing-nginx.conf"),
            "--json",
        ]
        bad_venv = subprocess.run(
            base + ["--venv-dir", str(tmp_path / "missing-venv")],
            capture_output=True,
            text=True,
            check=False,
        )
        assert bad_venv.returncode == 1
        bad_payload = json.loads(bad_venv.stdout)
        assert "production_venv_missing" in bad_payload["errors"]

        bad_release = subprocess.run(
            base + ["--venv-dir", str(release / ".venv"), "--expected-release", SHA2],
            capture_output=True,
            text=True,
            check=False,
        )
        assert bad_release.returncode == 1
        assert "release_version_mismatch" in json.loads(bad_release.stdout)["errors"]
    finally:
        server.close()


# ---------------------------------------------------------------------------
# FIX-01..03: unit contract and isolated first runs
# ---------------------------------------------------------------------------


def test_t18_systemd_units_static_contract(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    assert result.returncode == 0, result.stderr
    for unit in (
        "pocket48-ops-monitor-mobile.service",
        "pocket48-ops-deadman-mobile.service",
        "pocket48-mobile-backup.service",
    ):
        text = unit_path(root, unit).read_text(encoding="utf-8")
        parser = configparser.ConfigParser(strict=False, interpolation=None)
        parser.read_string(text)
        service = parser["Service"]
        assert service["Type"] == "oneshot"
        assert service["User"] == "pocket48"
        assert service["Group"] == "pocket48"
        assert service["NoNewPrivileges"] == "true"
        assert service["ProtectSystem"] == "strict"
        assert service["UMask"] == "0077"
        assert "ExecStart=" in text
        assert "EnvironmentFile=/etc/pocket48-mobile/app.env" in text
        read_write = set(service["ReadWritePaths"].split())
        if unit == "pocket48-mobile-backup.service":
            assert "/var/lib/pocket48-mobile" in read_write
            assert "/var/backups/pocket48-mobile" in read_write
            assert "/run/pocket48-mobile" in read_write
        elif unit == "pocket48-ops-deadman-mobile.service":
            assert "/var/lib/pocket48-mobile/ops-monitor" in read_write
            assert "/run/pocket48-mobile" in text  # read-only runtime access
        else:
            assert "/var/lib/pocket48-mobile" in read_write
            assert "/run/pocket48-mobile" in read_write
            assert "EnvironmentFile=-/etc/pocket48-mobile/ops-monitor.env" in text
    for timer, calendar in (
        ("pocket48-mobile-backup.timer", "*-*-* 03:30:00 Asia/Shanghai"),
        ("pocket48-ops-monitor-mobile.timer", "*-*-* *:*:00"),
        ("pocket48-ops-deadman-mobile.timer", "*-*-* *:0/2:30"),
    ):
        text = unit_path(root, timer).read_text(encoding="utf-8")
        parser = configparser.ConfigParser(strict=False, interpolation=None)
        parser.read_string(text)
        assert parser["Timer"]["OnCalendar"] == calendar
        assert parser["Timer"]["Unit"] in UNITS
    backup_timer = unit_path(root, "pocket48-mobile-backup.timer").read_text(
        encoding="utf-8"
    )
    assert "RandomizedDelaySec=20m" in backup_timer
    backup_service = unit_path(root, "pocket48-mobile-backup.service").read_text(
        encoding="utf-8"
    )
    assert "POCKET48_BACKUP_DIR=/var/backups/pocket48-mobile" in backup_service


def _monitor_env(
    tmp_path: Path, root: Path, data_dir: Path, systemctl: Path, health_url: str
) -> dict[str, str]:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemAvailable: 2000000 kB\n", encoding="utf-8")
    vmstat = tmp_path / "vmstat"
    vmstat.write_text("oom_kill 0\n", encoding="utf-8")
    proc_root = tmp_path / "proc-empty"
    proc_root.mkdir()
    return {
        "OPS_DEPLOY_PROFILE": "mobile",
        "OPS_APP_ENV_FILE": str(root / "etc" / "pocket48-mobile" / "app.env"),
        "OPS_HEALTH_URL": health_url,
        "OPS_METRICS_URL": "",
        "OPS_SYSTEMCTL_BIN": str(systemctl),
        "OPS_RUNTIME_DIR": str(root / "run" / "pocket48-mobile"),
        "OPS_BACKUP_DIR": str(root / "var" / "backups" / "pocket48-mobile"),
        "OPS_STATE_DIR": str(data_dir / "ops-monitor"),
        "OPS_MEMINFO_PATH": str(meminfo),
        "OPS_VMSTAT_PATH": str(vmstat),
        "OPS_PROC_ROOT": str(proc_root),
        "OPS_DISK_USAGE_THRESHOLD_PERCENT": "99.99",
        "OPS_DISK_MIN_FREE_BYTES": "1",
        "OPS_ALERT_WEBHOOK_URL": "",
        "OPS_METRICS_TOKEN": "",
    }


def test_t19_isolated_first_backup_monitor_and_deadman_runs(tmp_path):
    root, release, app_env = make_layout(tmp_path)
    data_dir = root / "var" / "lib" / "pocket48-mobile"
    data_dir.mkdir(parents=True)
    app_env.write_text(
        f"DATA_DIR={data_dir}\nDATABASE_NAME=db.sqlite3\n", encoding="utf-8"
    )
    db = data_dir / "db.sqlite3"
    Database(db).initialize()
    backups = root / "var" / "backups" / "pocket48-mobile"
    runtime = root / "run" / "pocket48-mobile"
    runtime.mkdir(parents=True)
    (runtime / "mobile-worker-heartbeat").write_text(
        json.dumps({"updated_ms": int(time.time() * 1000), "pid": 1}),
        encoding="utf-8",
    )
    systemctl, _log, _state = make_systemctl(tmp_path, release)

    # 1) SQLite backup exactly as the systemd service would run it.
    backup_env = {
        **os.environ,
        "POCKET48_DEPLOY_PROFILE": "mobile",
        "DATA_DIR": str(data_dir),
        "DATABASE_NAME": "db.sqlite3",
        "POCKET48_BACKUP_DIR": str(backups),
        "POCKET48_OPERATION_LOCK": str(runtime / "ops-operation.lock"),
        "POCKET48_BACKUP_PYTHON": sys.executable,
    }
    backup = subprocess.run(
        ["bash", str(ROOT / "scripts" / "backup-sqlite.sh")],
        capture_output=True,
        text=True,
        env=backup_env,
        check=False,
    )
    assert backup.returncode == 0, backup.stderr
    marker = json.loads((backups / "last-success.json").read_text(encoding="utf-8"))
    backup_file = backups / marker["filename"]
    assert backup_file.is_file()
    assert marker["integrity"] == "ok"
    assert marker["sha256"] == hashlib.sha256(backup_file.read_bytes()).hexdigest()
    assert marker["size_bytes"] == backup_file.stat().st_size

    # 2) Dead-man check without prior monitor state reports staleness only.
    deadman_env = {
        **os.environ,
        "OPS_STATE_DIR": str(data_dir / "ops-monitor"),
        "OPS_ALERT_WEBHOOK_URL": "",
    }
    deadman = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "ops_deadman.py"), "--print-summary"],
        capture_output=True,
        text=True,
        env=deadman_env,
        check=False,
    )
    assert deadman.returncode == 0, deadman.stderr
    summary = json.loads(deadman.stdout)
    assert summary["stale"] is True
    assert summary["external_watchdog"] == "not_configured_pending_authorization"
    assert summary["delivered"] == 0

    # 3) Monitor runs once against isolated paths and a loopback health URL.
    server = HealthServer()
    try:
        env = {
            **os.environ,
            **_monitor_env(tmp_path, root, data_dir, systemctl, server.url),
            "PYTHONPATH": str(ROOT / "src"),
        }
        monitor = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "from pocket48_summarizer.ops_monitor import main;"
                    "raise SystemExit(main(['--print-summary']))"
                ),
            ],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert monitor.returncode == 0, monitor.stderr
        monitor_summary = json.loads(monitor.stdout)
        assert monitor_summary["network_requests"] >= 1
        assert (data_dir / "ops-monitor" / "state.json").is_file()
    finally:
        server.close()


def test_t20_no_secret_leakage_and_no_network_side_effects(tmp_path):
    root, release, app_env = make_layout(tmp_path)
    original = app_env.read_text(encoding="utf-8")
    app_env.write_text(
        original + "OPS_METRICS_TOKEN=super-secret-token-value\n",
        encoding="utf-8",
    )
    data_dir = root / "var" / "lib" / "pocket48-mobile"
    data_dir.mkdir(parents=True)
    db = data_dir / "db.sqlite3"
    Database(db).initialize()
    db_hash = hashlib.sha256(db.read_bytes()).hexdigest()
    env_path = root / "etc" / "pocket48-mobile" / "ops-monitor.env"
    env_path.write_text(
        "OPS_METRICS_TOKEN=super-secret-token-value\n", encoding="utf-8"
    )
    env_path.chmod(0o640)
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    backup_dir = Path(payload["backup_dir"])
    manifest_text = (backup_dir / "manifest.json").read_text(encoding="utf-8")
    assert "super-secret-token-value" not in result.stdout
    assert "super-secret-token-value" not in result.stderr
    assert "super-secret-token-value" not in manifest_text
    assert backup_dir.stat().st_mode & 0o777 == 0o700
    assert (backup_dir / "manifest.json").stat().st_mode & 0o777 == 0o600
    assert hashlib.sha256(db.read_bytes()).hexdigest() == db_hash
    for script in (INSTALLER, CHECK_DEPLOY):
        tree = ast.parse(script.read_text(encoding="utf-8"))
        imported = {
            node.names[0].name.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
        } | {
            (node.module or "").split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
        }
        for forbidden in ("socket", "urllib", "http", "requests", "httpx"):
            assert forbidden not in imported, (script.name, forbidden)


# ---------------------------------------------------------------------------
# FIX-06: transaction backup path safety
# ---------------------------------------------------------------------------


def _backup_root(root: Path) -> Path:
    """Installer transaction backup root (root-managed, 0700)."""
    return root / "var" / "backups" / "pocket48-ops-installer"


def _sqlite_backup_dir(root: Path) -> Path:
    """Daily SQLite backup directory owned by the service account."""
    return root / "var" / "backups" / "pocket48-mobile"


def _group_writable_identity() -> tuple[str, str]:
    """Simulate a root-owned service account whose group owns the directory."""
    import grp as grp_module

    if os.geteuid() == 0 and root_identity_ready():
        return "pocket48", "pocket48"
    return "root", grp_module.getgrgid(os.getgid()).gr_name


def _assert_fix06_rejected(root: Path, result, log: Path, state: Path) -> None:
    assert result.returncode != 0
    assert "unsafe directory" in result.stderr or "symbolic link" in result.stderr
    # No systemd interaction and no filesystem side effects.
    assert log.read_text(encoding="utf-8") == ""
    assert json.loads(state.read_text(encoding="utf-8")) == {}
    assert not (root / "etc" / "pocket48-mobile" / "ops-monitor.env").exists()
    assert not (root / "usr" / "local" / "lib" / "pocket48-mobile").exists()
    assert not (root / "var" / "lib" / "pocket48-mobile").exists()
    assert not (root / "var" / "backups" / "pocket48-mobile").exists()
    assert not list(root.rglob("ops-install-*"))


def _prepare_backup_tree(root: Path, *, root_mode: int, backups_mode: int) -> Path:
    (root / "var" / "backups").mkdir(parents=True)
    (root / "var").chmod(0o755)
    (root / "var" / "backups").chmod(backups_mode)
    backup_root = _backup_root(root)
    backup_root.mkdir()
    backup_root.chmod(root_mode)
    return backup_root


def test_fix06_var_backups_group_writable_is_refused(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    user, group = _group_writable_identity()
    gid = os.getgid()
    (root / "var" / "backups").mkdir(parents=True)
    (root / "var").chmod(0o755)
    (root / "var" / "backups").chmod(0o775)
    os.chown(root / "var" / "backups", os.getuid(), gid)
    sentinel = unit_path(root, "pocket48-ops-monitor-mobile.service")
    sentinel.write_text("# sentinel untouched\n", encoding="utf-8")
    systemctl, log, state = make_systemctl(tmp_path, release)
    result = run_installer(
        root, systemctl, "--service-user", user, "--service-group", group
    )
    _assert_fix06_rejected(root, result, log, state)
    assert "group-writable" in result.stderr
    assert sentinel.read_text(encoding="utf-8") == "# sentinel untouched\n"
    assert not _backup_root(root).exists()


def test_fix06_backup_root_group_writable_is_refused(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    user, group = _group_writable_identity()
    gid = os.getgid()
    backup_root = _prepare_backup_tree(root, root_mode=0o775, backups_mode=0o755)
    os.chown(backup_root, os.getuid(), gid)
    sentinel = unit_path(root, "pocket48-mobile-backup.timer")
    sentinel.write_text("# sentinel untouched\n", encoding="utf-8")
    systemctl, log, state = make_systemctl(tmp_path, release)
    result = run_installer(
        root, systemctl, "--service-user", user, "--service-group", group
    )
    _assert_fix06_rejected(root, result, log, state)
    assert "group-writable" in result.stderr
    assert sentinel.read_text(encoding="utf-8") == "# sentinel untouched\n"
    assert list(backup_root.iterdir()) == []


def test_fix06_backup_root_symlink_is_refused(tmp_path):
    outside = tmp_path / "outside-backup"
    outside.mkdir()
    root, release, _app_env = make_layout(tmp_path)
    (root / "var" / "backups").mkdir(parents=True)
    _backup_root(root).symlink_to(outside)
    systemctl, log, state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    _assert_fix06_rejected(root, result, log, state)
    assert "symbolic link" in result.stderr
    assert list(outside.iterdir()) == []


def test_fix06_backup_ancestor_symlink_is_refused(tmp_path):
    outside = tmp_path / "outside-backups"
    outside.mkdir()
    root, release, _app_env = make_layout(tmp_path)
    (root / "var").mkdir()
    (root / "var" / "backups").symlink_to(outside)
    systemctl, log, state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    _assert_fix06_rejected(root, result, log, state)
    assert "symbolic link" in result.stderr
    assert list(outside.iterdir()) == []


def test_fix06_backup_root_created_when_missing(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    assert result.returncode == 0, result.stderr
    backup_root = _backup_root(root)
    assert backup_root.is_dir()
    assert backup_root.stat().st_mode & 0o777 == 0o700
    payload = json.loads(result.stdout)
    backup_dir = Path(payload["backup_dir"])
    assert backup_dir.parent == backup_root
    assert backup_dir.stat().st_mode & 0o777 == 0o700
    assert (backup_dir / "manifest.json").stat().st_mode & 0o777 == 0o600


def test_fix06_existing_safe_backup_root_installs(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    backup_root = _prepare_backup_tree(root, root_mode=0o700, backups_mode=0o755)
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    assert result.returncode == 0, result.stderr
    assert backup_root.stat().st_mode & 0o777 == 0o700
    payload = json.loads(result.stdout)
    assert Path(payload["backup_dir"]).parent == backup_root
    plan = {entry["logical"]: entry for entry in payload["plan"]["directories"]}
    assert (
        plan["/var/backups/pocket48-ops-installer"].get("planned_mode", "0700")
        == "0700"
    )
    assert plan["/var/backups/pocket48-mobile"]["mode"] == "0750"


def test_fix06_dry_run_does_not_create_backup_paths(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl, "--dry-run")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert any(
        entry["logical"] == "/var/backups/pocket48-mobile"
        and entry["action"] == "create"
        for entry in payload["plan"]["directories"]
    )
    assert not (root / "var").exists()
    assert not _backup_root(root).exists()
    assert not _sqlite_backup_dir(root).exists()
    assert not list(root.rglob("ops-install-*"))


@requires_real_root
def test_fix06_real_root_backup_root_owned_by_root(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    assert result.returncode == 0, result.stderr
    backup_root = _backup_root(root)
    st = backup_root.stat()
    assert (st.st_uid, st.st_gid) == (0, 0)
    assert st.st_mode & 0o777 == 0o700
    payload = json.loads(result.stdout)
    assert Path(payload["backup_dir"]).stat().st_mode & 0o777 == 0o700


# ---------------------------------------------------------------------------
# FIX-07: split installer transaction backups from daily SQLite backups
# ---------------------------------------------------------------------------


def test_fix07_daily_backup_dir_is_service_writable_and_separate(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    assert result.returncode == 0, result.stderr
    daily = _sqlite_backup_dir(root)
    transaction = _backup_root(root)
    assert daily.is_dir() and transaction.is_dir()
    assert daily.stat().st_mode & 0o777 == 0o750
    assert daily.stat().st_mode & 0o007 == 0
    assert transaction.stat().st_mode & 0o777 == 0o700
    assert transaction.stat().st_mode & 0o077 == 0
    payload = json.loads(result.stdout)
    transaction_dir = Path(payload["backup_dir"])
    assert transaction_dir.parent == transaction
    assert (transaction_dir / "manifest.json").is_file()

    # Mapped-root simulation: the test process stands in for the service
    # account. Real UID/GID denial is covered by the root-only test below.
    created = daily / "pocket48-20260101T000000Z.sqlite3"
    created.write_bytes(b"backup")
    renamed = daily / "pocket48-20260101T000000Z.sqlite3.renamed"
    created.rename(renamed)
    assert renamed.read_bytes() == b"backup"


def test_fix07_dry_run_plan_separates_backup_directories(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl, "--dry-run")
    assert result.returncode == 0, result.stderr
    plan = {
        entry["logical"]: entry
        for entry in json.loads(result.stdout)["plan"]["directories"]
    }
    daily = plan["/var/backups/pocket48-mobile"]
    transaction = plan["/var/backups/pocket48-ops-installer"]
    assert daily["action"] == "create"
    assert daily["owner"] == "pocket48:pocket48"
    assert daily["planned_mode"] == "0750"
    assert daily["writable_by_service"] is True
    assert transaction["owner"] == "root:root"
    assert transaction["planned_mode"] == "0700"
    assert transaction["writable_by_service"] is False
    assert not (root / "var").exists()


def _run_as_service(script: str) -> subprocess.CompletedProcess[str]:
    import shutil as shutil_module

    if shutil_module.which("runuser"):
        command = ["runuser", "-u", "pocket48", "--", "sh", "-c", script]
    else:
        command = ["su", "-s", "/bin/sh", "pocket48", "-c", script]
    return subprocess.run(command, capture_output=True, text=True, check=False)


@requires_real_root
def test_fix07_real_root_service_writes_backups_but_not_transactions(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    assert result.returncode == 0, result.stderr
    daily = _sqlite_backup_dir(root)
    transaction_dir = Path(json.loads(result.stdout)["backup_dir"])
    written = _run_as_service(
        f'touch "{daily}/probe" && mv "{daily}/probe" "{daily}/probe.renamed"'
    )
    assert written.returncode == 0, written.stderr
    tamper_file = _run_as_service(f'touch "{transaction_dir}/tamper"')
    assert tamper_file.returncode != 0
    tamper_manifest = _run_as_service(f'printf x >> "{transaction_dir}/manifest.json"')
    assert tamper_manifest.returncode != 0


# ---------------------------------------------------------------------------
# FIX-08: per-level ancestor directory policy
# ---------------------------------------------------------------------------


def test_fix08_missing_ancestors_use_their_own_policy(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    assert result.returncode == 0, result.stderr
    expectations = {
        "/var": 0o755,
        "/var/backups": 0o755,
        "/usr": 0o755,
        "/usr/local": 0o755,
        "/usr/local/lib": 0o755,
    }
    for relative, mode in expectations.items():
        path = root / relative.lstrip("/")
        assert path.is_dir(), relative
        assert path.stat().st_mode & 0o777 == mode, relative
        assert path.stat().st_mode & 0o022 == 0, relative
    transaction = _backup_root(root)
    assert transaction.stat().st_mode & 0o777 == 0o700
    assert transaction.stat().st_mode & 0o077 == 0
    daily = _sqlite_backup_dir(root)
    assert daily.stat().st_mode & 0o777 == 0o750
    # Traversal of /var/backups stays possible for the service account while
    # writes there are denied by mode; the daily directory stays writable.
    assert os.access(root / "var" / "backups", os.X_OK)
    assert (root / "var" / "backups").stat().st_mode & 0o022 == 0
    probe = daily / "probe.sqlite3"
    probe.write_bytes(b"x")
    probe.rename(daily / "probe.renamed")
    assert (daily / "probe.renamed").read_bytes() == b"x"


@requires_real_root
def test_fix08_real_root_backup_permission_matrix(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    assert result.returncode == 0, result.stderr
    transaction = _backup_root(root)
    daily = _sqlite_backup_dir(root)
    transaction_dir = Path(json.loads(result.stdout)["backup_dir"])
    backups_parent = root / "var" / "backups"

    traverse = _run_as_service(f'test -x "{backups_parent}"')
    assert traverse.returncode == 0, traverse.stderr
    parent_write = _run_as_service(f'touch "{backups_parent}/probe"')
    assert parent_write.returncode != 0
    daily_write = _run_as_service(
        f'printf x > "{daily}/probe" && mv "{daily}/probe" "{daily}/probe.renamed"'
    )
    assert daily_write.returncode == 0, daily_write.stderr
    assert backups_parent.stat().st_mode & 0o777 == 0o755
    transaction_enter = _run_as_service(
        f'test -x "{transaction}" && ls "{transaction}"'
    )
    assert transaction_enter.returncode != 0
    manifest_read = _run_as_service(f'cat "{transaction_dir}/manifest.json"')
    assert manifest_read.returncode != 0
    manifest_write = _run_as_service(f'printf x >> "{transaction_dir}/manifest.json"')
    assert manifest_write.returncode != 0


# ---------------------------------------------------------------------------
# Permission model convergence: traverse, policy mismatch, service writability
# ---------------------------------------------------------------------------


def test_permission_model_rejects_non_traversable_backup_parent(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    user, group = _group_writable_identity()
    (root / "var" / "backups").mkdir(parents=True)
    (root / "var").chmod(0o755)
    (root / "var" / "backups").chmod(0o700)
    systemctl, log, state = make_systemctl(tmp_path, release)
    result = run_installer(
        root, systemctl, "--service-user", user, "--service-group", group
    )
    _assert_fix06_rejected(root, result, log, state)
    assert "cannot traverse" in result.stderr
    assert "expected" in result.stderr


def test_permission_model_rejects_readonly_daily_backup_dir(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    user, group = _group_writable_identity()
    (root / "var" / "backups").mkdir(parents=True)
    (root / "var").chmod(0o755)
    (root / "var" / "backups").chmod(0o755)
    daily = _sqlite_backup_dir(root)
    daily.mkdir()
    daily.chmod(0o700)
    systemctl, log, state = make_systemctl(tmp_path, release)
    result = run_installer(
        root, systemctl, "--service-user", user, "--service-group", group
    )
    assert result.returncode != 0
    assert "not writable by the service account" in result.stderr
    assert "expected" in result.stderr
    assert log.read_text(encoding="utf-8") == ""
    assert list(daily.iterdir()) == []
    assert json.loads(state.read_text(encoding="utf-8")) == {}


def test_permission_model_rejects_world_writable_script_parent(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    (root / "usr" / "local").mkdir(parents=True)
    (root / "usr").chmod(0o755)
    (root / "usr" / "local").chmod(0o777)
    systemctl, log, state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    _assert_fix06_rejected(root, result, log, state)
    assert "world-writable" in result.stderr


@requires_real_root
def test_permission_model_real_root_rejects_more_permissive_backup_parent(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    (root / "var" / "backups").mkdir(parents=True)
    (root / "var").chmod(0o755)
    (root / "var" / "backups").chmod(0o777)
    systemctl, log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    assert result.returncode != 0
    assert "unsafe directory" in result.stderr
    assert "expected root:root mode 0755" in result.stderr
    assert log.read_text(encoding="utf-8") == ""


# ---------------------------------------------------------------------------
# ENV_DIR policy: root:pocket48 0750 (traverse + read, never write)
# ---------------------------------------------------------------------------


def test_env_dir_requires_service_traverse(tmp_path):
    root, release, app_env = make_layout(tmp_path)
    env_dir = app_env.parent
    # 0600 removes execute/traverse for everyone, including this test process:
    # inspect the directory entry first, then restore traverse before checking
    # anything inside it.
    env_dir.chmod(0o600)
    user, group = _group_writable_identity()
    systemctl, log, state = make_systemctl(tmp_path, release)
    try:
        result = run_installer(
            root, systemctl, "--service-user", user, "--service-group", group
        )
        assert result.returncode != 0
        assert "cannot traverse" in result.stderr
        assert "expected root:" in result.stderr
        assert "mode 0750" in result.stderr
        # Fail closed before any systemd interaction or write.
        assert log.read_text(encoding="utf-8") == ""
        assert json.loads(state.read_text(encoding="utf-8")) == {}
        # The installer must not chmod/chown the configuration directory.
        assert env_dir.stat().st_mode & 0o777 == 0o600
    finally:
        env_dir.chmod(0o755)
    assert not (env_dir / "ops-monitor.env").exists()
    assert not (root / "usr" / "local" / "lib" / "pocket48-mobile").exists()
    assert not (root / "var" / "lib" / "pocket48-mobile").exists()
    assert not (root / "var" / "backups" / "pocket48-mobile").exists()
    assert not list(root.rglob("ops-install-*"))
    assert env_dir.stat().st_mode & 0o777 == 0o755


def test_env_dir_plan_uses_root_service_policy(tmp_path):
    root, release, _app_env = make_layout(tmp_path)
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl, "--dry-run")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    plan = {entry["logical"]: entry for entry in payload["plan"]["directories"]}
    env_entry = plan["/etc/pocket48-mobile"]
    assert env_entry["owner"] == "root:pocket48"
    assert env_entry["planned_mode"] == "0750"
    assert env_entry["writable_by_service"] is False
    files = {entry["logical"]: entry for entry in payload["plan"]["files"]}
    assert files["/etc/pocket48-mobile/ops-monitor.env"]["owner"] == "root:pocket48"
    assert files["/etc/pocket48-mobile/ops-monitor.env"]["mode"] == "0640"


@requires_real_root
def test_env_dir_root_service_policy_accepts_and_restricts_service(tmp_path):
    import grp as _grp

    root, release, app_env = make_layout(tmp_path)
    env_dir = app_env.parent
    service_gid = _grp.getgrnam("pocket48").gr_gid
    os.chown(env_dir, 0, service_gid)
    env_dir.chmod(0o750)
    os.chown(app_env, 0, service_gid)
    app_env.chmod(0o640)
    systemctl, _log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    assert result.returncode == 0, result.stderr
    st = env_dir.stat()
    assert (st.st_uid, st.st_gid, st.st_mode & 0o777) == (0, service_gid, 0o750)
    ops_env = env_dir / "ops-monitor.env"
    ops_st = ops_env.stat()
    assert (ops_st.st_uid, ops_st.st_gid, ops_st.st_mode & 0o777) == (
        0,
        _grp.getgrnam("pocket48").gr_gid,
        0o640,
    )
    assert _run_as_service(f'test -x "{env_dir}"').returncode == 0
    assert _run_as_service(f'test -r "{app_env}"').returncode == 0
    assert _run_as_service(f'cat "{app_env}"').returncode == 0
    assert _run_as_service(f'touch "{env_dir}/probe"').returncode != 0
    assert _run_as_service(f'printf x >> "{ops_env}"').returncode != 0
    assert env_dir.stat().st_mode & 0o777 == 0o750
    assert ops_env.stat().st_mode & 0o777 == 0o640


@requires_real_root
def test_env_dir_root_root_mode_is_rejected(tmp_path):
    root, release, app_env = make_layout(tmp_path)
    env_dir = app_env.parent
    os.chown(env_dir, 0, 0)
    env_dir.chmod(0o750)
    os.chown(app_env, 0, 0)
    systemctl, log, _state = make_systemctl(tmp_path, release)
    result = run_installer(root, systemctl)
    assert result.returncode != 0
    assert "cannot traverse" in result.stderr
    assert log.read_text(encoding="utf-8") == ""
