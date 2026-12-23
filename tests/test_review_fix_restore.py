from __future__ import annotations

import asyncio
import fcntl
import grp
import json
import os
import pwd
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
MIGRATIONS = ROOT / "src" / "pocket48_summarizer" / "migrations"
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

import ops_restore  # noqa: E402
from pocket48_summarizer.config import Settings  # noqa: E402
from pocket48_summarizer.db import Database  # noqa: E402
from pocket48_summarizer.mobile.api import create_mobile_service  # noqa: E402
from pocket48_summarizer.mobile.safety_gate import GATE_FILENAME  # noqa: E402


def _root_pocket48_ready() -> bool:
    if os.geteuid() != 0:
        return False
    try:
        pwd.getpwnam("pocket48")
        grp.getgrnam("pocket48")
    except KeyError:
        return False
    return True


requires_real_root_pocket48 = pytest.mark.skipif(
    not _root_pocket48_ready(),
    reason="needs root plus an existing pocket48 account",
)


def _run_as_pocket48(*args: str) -> subprocess.CompletedProcess[str]:
    if shutil.which("runuser"):
        command = ["runuser", "-u", "pocket48", "--", *args]
    else:
        script = " ".join(shlex.quote(arg) for arg in args)
        command = ["su", "-s", "/bin/sh", "pocket48", "-c", script]
    return subprocess.run(command, capture_output=True, text=True, check=False)


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    return connection


def seed_full_db(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Database(path).initialize()
    c = _connect(path)
    try:
        c.execute(
            """INSERT INTO users(id,username,username_normalized,password_hash,
               is_admin,is_active,failed_login_count,created_at)
               VALUES('u1','u1','u1','',0,1,0,datetime('now'))"""
        )
        c.execute(
            """INSERT INTO mobile_uploads(id,owner_id,object_key,declaration_json,size_bytes,
               actual_bytes,state,verified_ms,created_ms,grant_until_ms,reserve_until_ms)
               VALUES('up1','u1','mobile/v1/audio/up1','{}',10,10,'verified',100,100,200,200)"""
        )
        c.execute(
            """INSERT INTO mobile_jobs(id,owner_id,upload_id,source_json,audio_json,options_json,
               state,modules_json,created_ms,updated_ms,next_run_ms)
               VALUES('job1','u1','up1','{}','{}','{}','queued','{}',100,100,100)"""
        )
        c.execute(
            """INSERT INTO mobile_budget(id,currency,limit_micros,spent_micros,
               reserved_micros,unknown_micros,guard_state,pricing_version,updated_ms)
               VALUES(1,'CNY',5000000,100,300,0,'ok','cn-2026-12',100)"""
        )
        c.execute(
            """INSERT INTO mobile_budget_calls(job_id,stage,call_key,state,reserved_micros,
               actual_micros,currency,pricing_version,created_ms,updated_ms)
               VALUES('job1','summary','settled-1','settled',200,100,'CNY','cn-2026-12',100,100)"""
        )
        c.execute(
            """INSERT INTO mobile_budget_calls(job_id,stage,call_key,state,reserved_micros,
               actual_micros,currency,pricing_version,created_ms,updated_ms)
               VALUES('job1','summary','calling-1','calling',300,NULL,'CNY','cn-2026-12',100,100)"""
        )
        c.execute(
            """INSERT INTO mobile_stages(job_id,stage,attempt,input_digest,adapter_version,
               submit_state,remote_id,started_ms)
               VALUES('job1','transcribing',1,'d','v1','submitted','remote-1',100)"""
        )
        c.execute(
            """INSERT INTO mobile_results(job_id,result_version,payload_json,created_ms)
               VALUES('job1',1,'{"ok":true}',100)"""
        )
        c.execute(
            """INSERT INTO jobs(id,source_url,live_id,status,stage,oss_object_key,
               created_at,updated_at)
               VALUES('legacy1','https://example.invalid/l','live1','completed','done',
                      'pocket48-summarizer/legacy1.mp3','2027-01-01','2027-01-01')"""
        )
        c.commit()
    finally:
        c.close()
    return path


def make_backup(source: Path, destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(source) as src:
        with sqlite3.connect(destination) as dst:
            src.backup(dst)
    return destination


def _props_file(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def stopped_props() -> str:
    return (
        "LoadState=loaded\nActiveState=inactive\nSubState=dead\n"
        "MainPID=0\nExecStart=\nWorkingDirectory=\nDropInPaths=\n"
    )


def active_props() -> str:
    return (
        "LoadState=loaded\nActiveState=active\nSubState=running\n"
        "MainPID=1234\nExecStart=\nWorkingDirectory=\nDropInPaths=\n"
    )


def make_systemctl(
    root: Path,
    *,
    api_props: str | None = None,
    worker_props: str | None = None,
    exit_code: int = 0,
    stderr: str = "",
) -> Path:
    api = _props_file(root / "api.props", api_props or stopped_props())
    worker = _props_file(root / "worker.props", worker_props or stopped_props())
    default = _props_file(root / "default.props", stopped_props())
    script = root / "systemctl"
    script.write_text(
        "#!/bin/sh\n"
        f"if [ {exit_code} -ne 0 ]; then echo '{stderr}' >&2; exit {exit_code}; fi\n"
        'case "$*" in\n'
        f"  *pocket48-mobile-api.service*) cat '{api}' ;;\n"
        f"  *pocket48-mobile-worker.service*) cat '{worker}' ;;\n"
        f"  *) cat '{default}' ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def setup_production_case(tmp_path: Path, **systemd_kwargs):
    root = tmp_path / "prod-root"
    prod_dir = root / "data"
    prod_dir.mkdir(parents=True)
    current = seed_full_db(prod_dir / "pocket48.sqlite3")
    backup = make_backup(current, root / "backups" / "backup.sqlite3")
    runtime = root / "runtime"
    proc_root = root / "proc"
    proc_root.mkdir()
    systemctl = make_systemctl(root, **systemd_kwargs)
    preserve = root / "preserve"
    common = dict(
        replace=True,
        confirm_production=True,
        production_db=current,
        protected_paths=[prod_dir],
        backup_dir=preserve,
        runtime_dir=runtime,
        proc_root=proc_root,
        systemctl_bin=str(systemctl),
        service_user=None,
    )
    return current, backup, common, root


def mutate_current_with_side_effects(current: Path) -> None:
    c = _connect(current)
    try:
        # Added settled, calling and unknown calls; ledger adjusted consistently.
        c.execute(
            """INSERT INTO mobile_budget_calls(job_id,stage,call_key,state,reserved_micros,
               actual_micros,currency,pricing_version,created_ms,updated_ms)
               VALUES('job1','summary','settled-2','settled',400,250,'CNY','cn-2026-12',200,200)"""
        )
        c.execute(
            """INSERT INTO mobile_budget_calls(job_id,stage,call_key,state,reserved_micros,
               actual_micros,currency,pricing_version,created_ms,updated_ms)
               VALUES('job1','summary','calling-2','calling',50,NULL,'CNY','cn-2026-12',200,200)"""
        )
        c.execute(
            """INSERT INTO mobile_budget_calls(job_id,stage,call_key,state,reserved_micros,
               actual_micros,currency,pricing_version,created_ms,updated_ms)
               VALUES('job1','summary','unknown-2','unknown',60,NULL,'CNY','cn-2026-12',200,200)"""
        )
        c.execute(
            "UPDATE mobile_budget SET spent_micros=350, reserved_micros=350, "
            "unknown_micros=60, updated_ms=200 WHERE id=1"
        )
        c.execute(
            "UPDATE mobile_g4b_authorization SET state='consumed', job_id='job1', "
            "owner_id='u1', claimed_ms=200, updated_ms=200 WHERE id=1"
        )
        c.execute(
            """INSERT INTO mobile_uploads(id,owner_id,object_key,declaration_json,size_bytes,
               actual_bytes,state,verified_ms,created_ms,grant_until_ms,reserve_until_ms)
               VALUES('up2','u1','mobile/v1/audio/up2','{}',10,10,'verified',200,200,300,300)"""
        )
        c.execute(
            """INSERT INTO mobile_jobs(id,owner_id,upload_id,source_json,audio_json,options_json,
               state,modules_json,created_ms,updated_ms,next_run_ms)
               VALUES('job2','u1','up2','{}','{}','{}','completed','{}',200,200,200)"""
        )
        c.execute(
            """INSERT INTO mobile_stages(job_id,stage,attempt,input_digest,adapter_version,
               submit_state,remote_id,started_ms)
               VALUES('job2','transcribing',1,'d2','v1','submitted','remote-2',200)"""
        )
        c.execute(
            "UPDATE mobile_uploads SET state='deleted', cleanup_after_ms=1000 WHERE id='up1'"
        )
        c.execute(
            "UPDATE jobs SET oss_object_key='pocket48-summarizer/legacy1-new.mp3' "
            "WHERE id='legacy1'"
        )
        c.commit()
    finally:
        c.close()


def test_target_classification_protects_production_aliases_and_custom_db(
    tmp_path,
):
    prod_dir = tmp_path / "prod-data"
    prod_dir.mkdir()
    current = seed_full_db(prod_dir / "pocket48.sqlite3")
    backup = make_backup(current, tmp_path / "backup.sqlite3")
    unknown_target = tmp_path / "unknown.sqlite3"

    with pytest.raises(ops_restore.VerifyError, match="unknown target identity"):
        ops_restore.restore_backup(
            backup, unknown_target, MIGRATIONS, replace=True,
            backup_dir=tmp_path / "preserve",
            runtime_dir=tmp_path / "run",
            proc_root=tmp_path / "proc",
        )

    isolated = tmp_path / "isolated.sqlite3"
    with pytest.raises(ops_restore.VerifyError, match="cannot override"):
        ops_restore.restore_backup(
            backup, current, MIGRATIONS, replace=True, isolate=True,
            protected_paths=[prod_dir],
            backup_dir=tmp_path / "preserve",
            runtime_dir=tmp_path / "run",
            proc_root=tmp_path / "proc",
        )
    assert not isolated.exists()

    alias = tmp_path / "alias.sqlite3"
    alias.symlink_to(current)
    with pytest.raises(ops_restore.VerifyError, match="cannot override"):
        ops_restore.restore_backup(
            backup, alias, MIGRATIONS, replace=True, isolate=True,
            protected_paths=[prod_dir],
            backup_dir=tmp_path / "preserve",
            runtime_dir=tmp_path / "run",
            proc_root=tmp_path / "proc",
        )

    # Passing an unrelated --production-db cannot downgrade the real root.
    other = tmp_path / "other.sqlite3"
    with pytest.raises(ops_restore.VerifyError, match="confirm-production"):
        ops_restore.restore_backup(
            backup, current, MIGRATIONS, replace=True,
            production_db=other,
            protected_paths=[prod_dir],
            backup_dir=tmp_path / "preserve",
            runtime_dir=tmp_path / "run",
            proc_root=tmp_path / "proc",
        )


@pytest.mark.parametrize(
    "api_props,worker_props,label",
    [
        (active_props(), None, "api-running"),
        (None, active_props(), "worker-running"),
        (
            "LoadState=loaded\nActiveState=activating\nSubState=start\nMainPID=0\n",
            None,
            "api-activating",
        ),
        (
            None,
            "LoadState=loaded\nActiveState=deactivating\nSubState=stop\nMainPID=10\n",
            "worker-deactivating",
        ),
        (
            "LoadState=loaded\nActiveState=reloading\nSubState=reload\nMainPID=10\n",
            None,
            "api-reloading",
        ),
        (
            None,
            "LoadState=loaded\nActiveState=failed\nSubState=failed\nMainPID=0\n",
            "worker-failed",
        ),
        (
            "LoadState=not-found\nActiveState=inactive\nSubState=dead\nMainPID=0\n",
            None,
            "api-not-found",
        ),
    ],
)
def test_writer_service_states_refuse_restore(
    tmp_path, api_props, worker_props, label
):
    current, backup, common, root = setup_production_case(
        tmp_path,
        api_props=api_props,
        worker_props=worker_props,
    )
    original = current.read_bytes()
    with pytest.raises(ops_restore.VerifyError) as exc_info:
        ops_restore.restore_backup(backup, current, MIGRATIONS, **common)
    assert exc_info.value.stage == "writer_check", label
    assert current.read_bytes() == original
    assert not (current.parent / GATE_FILENAME).exists()


def test_systemctl_query_failure_and_unavailable_refuse_restore(tmp_path):
    current, backup, common, root = setup_production_case(
        tmp_path, exit_code=1, stderr="Failed to connect to bus"
    )
    original = current.read_bytes()
    with pytest.raises(ops_restore.VerifyError) as exc_info:
        ops_restore.restore_backup(backup, current, MIGRATIONS, **common)
    assert exc_info.value.stage == "writer_check"
    assert current.read_bytes() == original

    unavailable = dict(common)
    unavailable["systemctl_bin"] = "/nonexistent/systemctl"
    with pytest.raises(ops_restore.VerifyError) as exc_info:
        ops_restore.restore_backup(backup, current, MIGRATIONS, **unavailable)
    assert exc_info.value.stage == "writer_check"


def test_process_holding_db_and_lock_contention_refuse_restore(tmp_path):
    current, backup, common, root = setup_production_case(tmp_path)
    proc_pid = root / "proc" / "4242" / "fd"
    proc_pid.mkdir(parents=True)
    (proc_pid / "3").symlink_to(current)
    with pytest.raises(ops_restore.VerifyError) as exc_info:
        ops_restore.restore_backup(backup, current, MIGRATIONS, **common)
    assert "db_in_use" in str(exc_info.value.details)

    (proc_pid / "3").unlink()
    lock_path = root / "runtime" / "ops-operation.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        with pytest.raises(ops_restore.VerifyError) as exc_info:
            ops_restore.restore_backup(backup, current, MIGRATIONS, **common)
        assert exc_info.value.stage == "lock"
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_interrupted_journal_requires_acknowledgement(tmp_path):
    current, backup, common, root = setup_production_case(tmp_path)
    target = root / "isolated" / "pocket48.sqlite3"
    target.parent.mkdir()
    shutil.copyfile(current, target)
    journal = target.parent / "ops-restore-in-progress.json"
    journal.write_text('{"stage":"switching"}', encoding="utf-8")
    with pytest.raises(ops_restore.VerifyError, match="interrupted"):
        ops_restore.restore_backup(
            backup, target, MIGRATIONS, isolate=True, replace=True
        )
    result = ops_restore.restore_backup(
        backup,
        target,
        MIGRATIONS,
        isolate=True,
        replace=True,
        acknowledge_interrupted=True,
    )
    assert result["restored"] is True
    assert not journal.exists()


def test_wal_shm_quarantine_does_not_apply_old_wal(tmp_path):
    source = seed_full_db(tmp_path / "source" / "pocket48.sqlite3")
    backup = make_backup(source, tmp_path / "backup.sqlite3")
    current_dir = tmp_path / "current"
    current_dir.mkdir()
    current = current_dir / "pocket48.sqlite3"
    shutil.copyfile(source, current)
    writer = sqlite3.connect(current)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            """INSERT INTO jobs(id,source_url,live_id,status,stage,created_at,updated_at)
               VALUES('wal-only','https://example.invalid/l','live-wal','completed',
                      'done','2027-01-01','2027-01-01')"""
        )
        writer.commit()
        assert Path(str(current) + "-wal").exists()
        # Keep writer open so WAL side files exist during restore.
        result = ops_restore.restore_backup(
            backup,
            current,
            MIGRATIONS,
            isolate=True,
            replace=True,
            backup_dir=tmp_path / "preserve",
            runtime_dir=tmp_path / "run",
            proc_root=tmp_path / "proc",
        )
    finally:
        writer.close()
    assert result["restored"] is True
    with sqlite3.connect(current) as connection:
        ids = {row[0] for row in connection.execute("SELECT id FROM jobs")}
    assert "legacy1" in ids
    assert "wal-only" not in ids
    preserve = Path(result["preserve_dir"])
    assert (preserve / "current-raw.sqlite3-wal").exists()
    assert (preserve / "current-raw.sqlite3-shm").exists()


def test_audit_diff_reports_external_side_effects_and_corrupt_unknown(tmp_path):
    base = seed_full_db(tmp_path / "base" / "pocket48.sqlite3")
    backup = make_backup(base, tmp_path / "backup.sqlite3")
    identical = ops_restore.audit_restore_diff(base, backup)
    assert identical["current_readable"] is True
    assert identical["blocking"] is False

    mutate_current_with_side_effects(base)
    diff = ops_restore.audit_restore_diff(base, backup)
    assert diff["blocking"] is True
    cats = diff["categories"]
    assert cats["budget_ledger_changed"] is True
    assert cats["budget_calls"]["added"] == 3
    assert cats["budget_calls"]["added_by_state"] == {
        "settled": 1,
        "calling": 1,
        "unknown": 1,
    }
    assert cats["budget_calls"]["settled_actual_delta_micros"] == 250
    assert cats["authorization"]["changed"] is True
    assert cats["authorization"]["restore_transitions"] == {"consumed->available": 1}
    assert cats["jobs"]["added_in_current"] == 1
    assert cats["cloud_tasks"]["added_in_current"] == 1
    assert cats["cloud_tasks"]["remote_id_added"] == 1
    assert cats["uploads"]["added_in_current"] == 1
    assert cats["uploads"]["changed"] == 1
    assert cats["uploads"]["deleted_state_added"] == 1
    assert cats["oss_references"]["jobs"]["changed"] == 1

    corrupt = tmp_path / "corrupt.sqlite3"
    corrupt.write_bytes(b"not a database")
    unknown = ops_restore.audit_restore_diff(corrupt, backup)
    assert unknown["current_readable"] is False
    assert unknown["unknown"] is True
    assert unknown["blocking"] is True
    assert unknown["unknown_reason"] == "current_database_unreadable"


def test_production_restore_with_side_effects_requires_disaster_and_gate(
    tmp_path, monkeypatch
):
    current, backup, common, root = setup_production_case(tmp_path)
    mutate_current_with_side_effects(current)
    original = current.read_bytes()
    with pytest.raises(ops_restore.VerifyError) as exc_info:
        ops_restore.restore_backup(backup, current, MIGRATIONS, **common)
    assert exc_info.value.stage == "audit"
    assert current.read_bytes() == original
    assert not (current.parent / GATE_FILENAME).exists()

    with pytest.raises(ops_restore.VerifyError, match="--disaster-recovery"):
        ops_restore.restore_backup(
            backup, current, MIGRATIONS,
            disaster_recovery=True, authorization_reference="", recovery_plan="",
            **common,
        )

    result = ops_restore.restore_backup(
        backup,
        current,
        MIGRATIONS,
        disaster_recovery=True,
        authorization_reference="AUTH-TEST-001",
        recovery_plan="isolated restore drill and manual reconciliation",
        **common,
    )
    assert result["restored"] is True
    gate = current.parent / GATE_FILENAME
    assert gate.exists()
    assert gate.stat().st_mode & 0o777 == 0o600
    gate_payload = json.loads(gate.read_text(encoding="utf-8"))
    assert gate_payload["reason"] == "disaster_recovery"
    assert gate_payload["paid_capabilities_disabled"] is True
    assert result["frozen_calling_calls"] == 1
    assert result["frozen_calling_micros"] == 300
    with sqlite3.connect(current) as connection:
        states = dict(
            connection.execute("SELECT call_key,state FROM mobile_budget_calls")
        )
        auth_state = connection.execute(
            "SELECT state FROM mobile_g4b_authorization WHERE id=1"
        ).fetchone()[0]
    assert states["calling-1"] == "unknown"
    assert "calling-2" not in states
    assert auth_state == "available"
    preserve = Path(result["preserve_dir"])
    assert (preserve / "restore-audit.json").exists()
    assert (preserve / "restore-result.json").exists()
    assert (preserve / "current-snapshot.sqlite3").exists()

    # The frozen calling->unknown transition is itself a side-effect change:
    # normal restore is blocked again, while disaster restore keeps the gate
    # and does not double-freeze/release the amount.
    with pytest.raises(ops_restore.VerifyError) as exc_info:
        ops_restore.restore_backup(backup, current, MIGRATIONS, **common)
    assert exc_info.value.stage == "audit"
    assert gate.exists()

    # Gate keeps paid capabilities off across service restarts.
    data_dir = current.parent
    settings = Settings(
        _env_file=None,
        data_dir=data_dir,
        maintenance_dir=root / "run-alt",
        ffmpeg_path=sys.executable,
        enable_worker=False,
        mobile_api_enabled=True,
        mobile_upload_only_enabled=True,
        mobile_single_job_gate_enabled=True,
        auth_required=True,
        session_cookie_secure=True,
        mobile_oss_verified=True,
        mobile_oss_region="cn-beijing",
        aliyun_access_key_id="test-id",
        aliyun_access_key_secret="test-secret",
        aliyun_oss_endpoint="https://oss-cn-beijing.aliyuncs.com",
        aliyun_oss_public_endpoint="https://oss-cn-beijing.aliyuncs.com",
        aliyun_oss_bucket="test-bucket",
        mobile_analysis_enabled=True,
        mobile_highlights_enabled=True,
        mobile_highlight_reanalysis_enabled=True,
        dashscope_api_key="test-dashscope",
        llm_base_url="https://llm.example/v1",
        llm_api_key="test-llm",
        llm_model="test-model",
        external_retry_attempts=1,
        llm_token_limit_field="max_completion_tokens",
    )
    service = create_mobile_service(settings, Database(current))
    assert service.safety_gate_active is True
    assert service.adapter is None
    capabilities = service.capabilities()
    assert capabilities.analysis_enabled is False
    assert capabilities.highlights_enabled is False
    with pytest.raises(Exception) as problem:
        service.require_analysis()
    assert getattr(problem.value, "code", "") == "restore_safety_gate"
    worker = service.worker
    assert worker is not None and worker.safety_gate is True
    assert worker.claim() is None

    async def start_stop():
        await worker.start()
        assert len(worker.tasks) == 1
        assert worker.claim() is None
        await worker.stop()

    asyncio.run(start_stop())

    # Repeated disaster restore keeps frozen amount stable and gate persistent.
    result3 = ops_restore.restore_backup(
        backup,
        current,
        MIGRATIONS,
        disaster_recovery=True,
        authorization_reference="AUTH-TEST-001",
        recovery_plan="repeat restore drill",
        **common,
    )
    assert result3["frozen_calling_micros"] == 300
    assert gate.exists()
    with sqlite3.connect(current) as connection:
        unknown = connection.execute(
            "SELECT unknown_micros FROM mobile_budget WHERE id=1"
        ).fetchone()[0]
    assert unknown == 300
    assert gate.exists()


def test_corrupt_current_database_strict_disaster_preserves_forensics(tmp_path):
    current, backup, common, root = setup_production_case(tmp_path)
    current.write_bytes(b"corrupt-current-db")
    Path(str(current) + "-wal").write_bytes(b"wal-bytes")
    Path(str(current) + "-shm").write_bytes(b"shm-bytes")
    with pytest.raises(ops_restore.VerifyError) as exc_info:
        ops_restore.restore_backup(backup, current, MIGRATIONS, **common)
    assert exc_info.value.stage == "audit"
    details = exc_info.value.details
    assert details["audit"]["current_readable"] is False
    assert details["audit"]["unknown"] is True
    preserve = Path(details["preserve_dir"])
    assert (preserve / "current-raw.sqlite3").read_bytes() == b"corrupt-current-db"
    assert (preserve / "current-raw.sqlite3-wal").read_bytes() == b"wal-bytes"
    assert (preserve / "current-raw.sqlite3-shm").read_bytes() == b"shm-bytes"
    assert current.read_bytes() == b"corrupt-current-db"

    result = ops_restore.restore_backup(
        backup,
        current,
        MIGRATIONS,
        disaster_recovery=True,
        authorization_reference="AUTH-CORRUPT",
        recovery_plan="restore from last verified backup",
        **common,
    )
    assert result["restored"] is True
    assert Path(result["safety_gate"]).exists()
    assert ops_restore.verify_backup(current, MIGRATIONS)["integrity"] == "ok"


def _isolated_case(tmp_path: Path):
    current = seed_full_db(tmp_path / "isolated-data" / "pocket48.sqlite3")
    backup = make_backup(current, tmp_path / "backup.sqlite3")
    return current, backup


def test_fault_injection_pre_switch_failures_leave_target_untouched(
    tmp_path, monkeypatch
):
    current, backup = _isolated_case(tmp_path)
    original = current.read_bytes()
    run_kwargs = dict(
        isolate=True,
        replace=True,
        backup_dir=tmp_path / "preserve",
        runtime_dir=tmp_path / "run",
        proc_root=tmp_path / "proc",
    )

    def expect_pre_switch(error, patch_target, patch):
        monkeypatch.setattr(patch_target, patch)
        with pytest.raises((ops_restore.VerifyError, OSError)):
            ops_restore.restore_backup(backup, current, MIGRATIONS, **run_kwargs)
        assert current.read_bytes() == original
        assert not list(current.parent.glob(".pocket48-restore-*.tmp"))
        assert not (tmp_path / "run" / "ops-restore-in-progress.json").exists()
        monkeypatch.undo()

    # temp file creation failure
    def fail_mkstemp(*args, **kwargs):
        raise OSError("mkstemp failure")

    monkeypatch.setattr(ops_restore.tempfile, "mkstemp", fail_mkstemp)
    with pytest.raises(ops_restore.VerifyError) as exc_info:
        ops_restore.restore_backup(backup, current, MIGRATIONS, **run_kwargs)
    assert exc_info.value.stage == "staging"
    assert current.read_bytes() == original
    monkeypatch.undo()

    # copy failure
    monkeypatch.setattr(
        ops_restore,
        "_copy_backup_to_temp",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("copy failure")),
    )
    with pytest.raises(ops_restore.VerifyError) as exc_info:
        ops_restore.restore_backup(backup, current, MIGRATIONS, **run_kwargs)
    assert exc_info.value.stage == "staging"
    assert current.read_bytes() == original
    assert not list(current.parent.glob(".pocket48-restore-*.tmp"))
    monkeypatch.undo()

    # verify copy failure
    original_verify = ops_restore.verify_backup

    def fail_copy_verify(path, migrations):
        if path.name.endswith(".tmp"):
            raise ops_restore.VerifyError("verify copy failure")
        return original_verify(path, migrations)

    monkeypatch.setattr(ops_restore, "verify_backup", fail_copy_verify)
    with pytest.raises(ops_restore.VerifyError) as exc_info:
        ops_restore.restore_backup(backup, current, MIGRATIONS, **run_kwargs)
    assert exc_info.value.stage == "verify_copy"
    assert current.read_bytes() == original
    monkeypatch.undo()

    # ownership/chown failure
    monkeypatch.setattr(
        ops_restore.os,
        "chown",
        lambda *_a, **_k: (_ for _ in ()).throw(PermissionError("chown denied")),
    )
    with pytest.raises(ops_restore.VerifyError) as exc_info:
        ops_restore.restore_backup(backup, current, MIGRATIONS, **run_kwargs)
    assert exc_info.value.stage == "ownership"
    assert current.read_bytes() == original
    monkeypatch.undo()

    # WAL/SHM quarantine failure
    Path(str(current) + "-wal").write_bytes(b"old-wal")
    monkeypatch.setattr(
        ops_restore,
        "_quarantine_side_files",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("wal failure")),
    )
    with pytest.raises(ops_restore.VerifyError) as exc_info:
        ops_restore.restore_backup(backup, current, MIGRATIONS, **run_kwargs)
    assert exc_info.value.stage == "wal_handling"
    assert current.read_bytes() == original
    assert Path(str(current) + "-wal").read_bytes() == b"old-wal"
    monkeypatch.undo()
    Path(str(current) + "-wal").unlink()

    # switch failure restores original DB and side files
    Path(str(current) + "-wal").write_bytes(b"old-wal-2")
    original_replace = ops_restore.os.replace

    def fail_replace(source, destination):
        if Path(destination) == current:
            raise OSError("replace failure")
        return original_replace(source, destination)

    monkeypatch.setattr(ops_restore.os, "replace", fail_replace)
    with pytest.raises(ops_restore.VerifyError) as exc_info:
        ops_restore.restore_backup(backup, current, MIGRATIONS, **run_kwargs)
    assert exc_info.value.stage == "switch"
    assert exc_info.value.outcome == "pre_switch_failed"
    assert current.read_bytes() == original
    assert Path(str(current) + "-wal").read_bytes() == b"old-wal-2"
    assert not list(current.parent.glob(".pocket48-restore-*.tmp"))
    monkeypatch.undo()
    Path(str(current) + "-wal").unlink()


def test_post_switch_validation_failure_reports_changed_and_keeps_journal(
    tmp_path, monkeypatch
):
    current, backup = _isolated_case(tmp_path)
    original_verify = ops_restore.verify_backup

    def fail_post(path, migrations):
        if Path(path) == current:
            raise ops_restore.VerifyError(
                "post-switch check failed",
                stage="post_switch_verify",
                outcome="switched_post_validation_failed",
                switched=True,
            )
        return original_verify(path, migrations)

    monkeypatch.setattr(ops_restore, "verify_backup", fail_post)
    with pytest.raises(ops_restore.VerifyError) as exc_info:
        ops_restore.restore_backup(
            backup,
            current,
            MIGRATIONS,
            isolate=True,
            replace=True,
            backup_dir=tmp_path / "preserve",
            runtime_dir=tmp_path / "run",
            proc_root=tmp_path / "proc",
        )
    assert exc_info.value.outcome == "switched_post_validation_failed"
    assert exc_info.value.switched is True
    assert current.read_bytes() != b""
    assert (tmp_path / "preserve").exists()
    result_files = list((tmp_path / "preserve").glob("pre-restore-*/restore-result.json"))
    assert result_files
    result = json.loads(result_files[0].read_text(encoding="utf-8"))
    assert result["outcome"] == "switched_post_validation_failed"
    assert (tmp_path / "run" / "ops-restore-in-progress.json").exists()


def test_permissions_preserved_and_inaccessible_target_refused(
    isolated_traversable_tmp,
    local_test_identity,
):
    tmp_path = isolated_traversable_tmp
    identity = pwd.getpwnam(local_test_identity)
    current, backup = _isolated_case(tmp_path)
    current.parent.chmod(0o711)
    os.chmod(current, 0o640)
    stat_before = current.stat()
    result = ops_restore.restore_backup(
        backup,
        current,
        MIGRATIONS,
        isolate=True,
        replace=True,
        backup_dir=tmp_path / "preserve",
        runtime_dir=tmp_path / "run",
        proc_root=tmp_path / "proc",
        service_user=local_test_identity,
    )
    assert result["restored"] is True
    stat_after = current.stat()
    assert stat_after.st_uid == stat_before.st_uid
    assert stat_after.st_gid == stat_before.st_gid
    assert stat_after.st_mode & 0o777 == 0o640
    assert ops_restore._permission_ok(
        current, stat_after.st_uid, stat_after.st_gid, write=True
    )

    new_dir = tmp_path / "new-data"
    new_dir.mkdir()
    new_dir.chmod(0o711)
    new_target = new_dir / "pocket48.sqlite3"
    result2 = ops_restore.restore_backup(
        backup,
        new_target,
        MIGRATIONS,
        isolate=True,
        replace=False,
        backup_dir=tmp_path / "preserve2",
        runtime_dir=tmp_path / "run2",
        proc_root=tmp_path / "proc",
        service_user=local_test_identity,
    )
    assert result2["restored"] is True
    new_stat = new_target.stat()
    assert (new_stat.st_uid, new_stat.st_gid) == (
        identity.pw_uid,
        identity.pw_gid,
    )
    assert new_stat.st_mode & 0o777 == 0o600
    assert ops_restore._permission_ok(
        new_target, identity.pw_uid, identity.pw_gid, write=True
    )
    assert not ops_restore._permission_ok(
        new_target, identity.pw_uid + 1, identity.pw_gid + 1, write=True
    )

    missing_user = tmp_path / "missing-user.sqlite3"
    with pytest.raises(ops_restore.VerifyError, match="service user"):
        ops_restore.restore_backup(
            backup,
            missing_user,
            MIGRATIONS,
            isolate=True,
            replace=True,
            backup_dir=tmp_path / "preserve3",
            runtime_dir=tmp_path / "run3",
            proc_root=tmp_path / "proc",
            service_user="definitely-no-such-user-p48",
        )
    assert not missing_user.exists()


@requires_real_root_pocket48
def test_root_pocket48_restore_ownership_permissions_and_parent_traversal(
    isolated_traversable_tmp,
):
    root = isolated_traversable_tmp
    source = seed_full_db(root / "source" / "pocket48.sqlite3")
    backup = make_backup(source, root / "backup.sqlite3")
    target_dir = root / "restore-target"
    target_dir.mkdir()
    target_dir.chmod(0o711)
    target = target_dir / "pocket48.sqlite3"
    result = ops_restore.restore_backup(
        backup,
        target,
        MIGRATIONS,
        isolate=True,
        backup_dir=root / "preserve",
    )
    assert result["restored"] is True

    service_uid = pwd.getpwnam("pocket48").pw_uid
    service_gid = grp.getgrnam("pocket48").gr_gid
    stat_result = target.stat()
    assert (stat_result.st_uid, stat_result.st_gid) == (
        service_uid,
        service_gid,
    )
    assert stat_result.st_mode & 0o777 == 0o600
    for directory in (root, target_dir):
        dir_stat = directory.stat()
        assert dir_stat.st_mode & 0o777 == 0o711
        assert ops_restore._mode_allows(
            dir_stat, service_uid, service_gid, execute=True
        )
        assert not ops_restore._mode_allows(
            dir_stat, service_uid, service_gid
        )
    assert ops_restore._permission_ok(
        target, service_uid, service_gid, write=True
    )
    assert _run_as_pocket48("test", "-r", str(target)).returncode == 0
    assert _run_as_pocket48("test", "-x", str(root)).returncode == 0
    assert _run_as_pocket48("test", "-x", str(target_dir)).returncode == 0


def test_process_killed_during_staging_is_detected_fail_closed(tmp_path):
    current, backup, common, root = setup_production_case(tmp_path)
    original = current.read_bytes()
    script = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(ROOT / "scripts")!r})
sys.path.insert(0, {str(ROOT / "src")!r})
import ops_restore
ops_restore._copy_backup_to_temp = lambda *a, **k: time.sleep(60)
ops_restore.restore_backup(
    Path({str(backup)!r}),
    Path({str(current)!r}),
    Path({str(MIGRATIONS)!r}),
    replace=True,
    confirm_production=True,
    production_db=Path({str(current)!r}),
    protected_paths=[Path({str(current.parent)!r})],
    backup_dir=Path({str(root / "preserve")!r}),
    runtime_dir=Path({str(root / "runtime")!r}),
    proc_root=Path({str(root / "proc")!r}),
    systemctl_bin={str(root / "systemctl")!r},
)
"""
    process = subprocess.Popen([sys.executable, "-c", script])
    journal = root / "runtime" / "ops-restore-in-progress.json"
    try:
        deadline = time.time() + 15
        while time.time() < deadline and not journal.exists():
            time.sleep(0.05)
        assert journal.exists()
        os.kill(process.pid, signal.SIGKILL)
        process.wait(timeout=5)
    finally:
        if process.poll() is None:
            process.kill()
    assert current.read_bytes() == original
    assert journal.exists()
    assert (root / "runtime" / "ops-restore-maintenance").exists()
    with pytest.raises(ops_restore.VerifyError, match="interrupted"):
        ops_restore.restore_backup(
            backup, current, MIGRATIONS,
            **{**common, "backup_dir": root / "preserve-ack"},
        )
    result = ops_restore.restore_backup(
        backup,
        current,
        MIGRATIONS,
        acknowledge_interrupted=True,
        **{**common, "backup_dir": root / "preserve-ack"},
    )
    assert result["restored"] is True
    assert not journal.exists()
    assert not (root / "runtime" / "ops-restore-maintenance").exists()
    assert not (root / "runtime" / "worker-maintenance").exists()


def test_local_no_diff_with_unverified_external_state_keeps_gate(tmp_path):
    current, backup, common, root = setup_production_case(tmp_path)
    result = ops_restore.restore_backup(
        backup, current, MIGRATIONS, **common
    )
    assert result["restored"] is True
    assert result["audit"]["blocking"] is False
    assert result["audit"]["external_reconciliation_required"] is True
    assert result["audit"]["fully_verified"] is False
    assert result["external_reconciliation_pending"] is True
    gate = current.parent / GATE_FILENAME
    assert result["safety_gate"] == str(gate)
    assert gate.exists()
    payload = json.loads(gate.read_text(encoding="utf-8"))
    assert payload["reason"] == "external_reconciliation_pending"
    assert payload["paid_capabilities_disabled"] is True

    # Explicit external reconciliation confirmation + reference allows a
    # clean local restore without persisting a new gate.
    current2, backup2, common2, root2 = setup_production_case(
        tmp_path / "confirmed"
    )
    with pytest.raises(ops_restore.VerifyError, match="reconciliation reference"):
        ops_restore.restore_backup(
            backup2,
            current2,
            MIGRATIONS,
            external_reconciliation_confirmed=True,
            **common2,
        )
    result2 = ops_restore.restore_backup(
        backup2,
        current2,
        MIGRATIONS,
        external_reconciliation_confirmed=True,
        external_reconciliation_reference="RECONCILE-TEST-001",
        **common2,
    )
    assert result2["audit"]["fully_verified"] is True
    assert result2["external_reconciliation_pending"] is False
    assert result2["safety_gate"] is None
    assert not (current2.parent / GATE_FILENAME).exists()


@pytest.mark.parametrize(
    "error",
    [
        PermissionError(13, "Permission denied"),
        OSError(5, "Input/output error"),
    ],
)
def test_proc_scan_unverifiable_errors_fail_closed(
    tmp_path, monkeypatch, error
):
    current, backup, common, root = setup_production_case(tmp_path)
    fd_dir = root / "proc" / "555" / "fd"
    fd_dir.mkdir(parents=True)
    (fd_dir / "7").write_text("", encoding="utf-8")
    original = current.read_bytes()

    def fail_readlink(_path):
        raise error

    monkeypatch.setattr(ops_restore.os, "readlink", fail_readlink)
    with pytest.raises(ops_restore.VerifyError) as exc_info:
        ops_restore.restore_backup(backup, current, MIGRATIONS, **common)
    assert exc_info.value.stage == "writer_check"
    problems = exc_info.value.details["problems"]
    assert any(item["state"] == "unverifiable" for item in problems)
    assert current.read_bytes() == original


@pytest.mark.parametrize(
    "error",
    [
        FileNotFoundError(2, "No such file or directory"),
        PermissionError(13, "Permission denied"),
    ],
)
def test_proc_root_iterdir_failure_fails_closed(tmp_path, monkeypatch, error):
    current, backup, common, root = setup_production_case(tmp_path)
    original = current.read_bytes()
    proc_root = Path(common["proc_root"])
    original_is_dir = Path.is_dir
    original_iterdir = Path.iterdir

    def fake_is_dir(self):
        if self == proc_root:
            return True
        return original_is_dir(self)

    def fake_iterdir(self):
        if self == proc_root:
            raise error
        return original_iterdir(self)

    monkeypatch.setattr(Path, "is_dir", fake_is_dir)
    monkeypatch.setattr(Path, "iterdir", fake_iterdir)
    with pytest.raises(ops_restore.VerifyError) as exc_info:
        ops_restore.restore_backup(backup, current, MIGRATIONS, **common)
    assert exc_info.value.stage == "writer_check"
    assert exc_info.value.outcome == "pre_switch_failed"
    problems = exc_info.value.details["problems"]
    assert any(item["state"] == "unverifiable" for item in problems)
    assert current.read_bytes() == original
    assert not (root / "preserve").exists()
    assert not (root / "runtime" / "ops-restore-in-progress.json").exists()
    assert not list(current.parent.glob(".pocket48-restore-*.tmp"))


def test_proc_scan_enoent_process_exit_is_ignored(tmp_path, monkeypatch):
    current, backup, common, root = setup_production_case(tmp_path)
    fd_dir = root / "proc" / "556" / "fd"
    fd_dir.mkdir(parents=True)
    (fd_dir / "8").write_text("", encoding="utf-8")

    def gone(_path):
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(ops_restore.os, "readlink", gone)
    result = ops_restore.restore_backup(
        backup,
        current,
        MIGRATIONS,
        **{**common, "backup_dir": root / "preserve-enoent"},
    )
    assert result["restored"] is True
