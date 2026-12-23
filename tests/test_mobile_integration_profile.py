from __future__ import annotations

import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

from pocket48_summarizer.config import Settings
from pocket48_summarizer.db import Database

ROOT = Path(__file__).parents[1]
PROFILE = ROOT / "deploy" / "mobile-integration.env.example"
SHARED = ROOT / "deploy" / "app.env.example"
PREFLIGHT = ROOT / "scripts" / "mobile-preflight.sh"


def parse(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            key, _, value = line.partition("=")
            values[key] = value
    return values


def load_settings(monkeypatch, tmp_path: Path) -> tuple[Settings, dict[str, str]]:
    """Load the profile through the real Settings, redirecting only the two directories."""
    values = parse(PROFILE)
    for key in {*values, "DATABASE_PATH"}:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)  # a stray ./data or .env in the repo must not matter
    effective = {k: v for k, v in values.items() if v != ""}
    effective["DATA_DIR"] = str(tmp_path / "data")
    effective["MAINTENANCE_DIR"] = str(tmp_path / "run")
    env = tmp_path / "profile.env"
    env.write_text("\n".join(f"{k}={v}" for k, v in effective.items()))
    return Settings(_env_file=env), values


def test_profile_does_not_use_nonexistent_settings():
    values = parse(PROFILE)
    assert "DATABASE_PATH" not in values
    for required in ("DATA_DIR", "DATABASE_NAME", "MAINTENANCE_DIR", "APP_PORT"):
        assert required in values


def test_profile_pins_mobile_model_and_keeps_paid_gates_off():
    values = parse(PROFILE)
    assert values["DASHSCOPE_ASR_MODEL"] == "paraformer-v2"
    assert values["MOBILE_SINGLE_JOB_GATE_ENABLED"] == "false"
    assert values["MOBILE_BUDGET_CNY"] == "5"
    for gate in (
        "MOBILE_UPLOAD_ONLY_ENABLED",
        "MOBILE_OSS_VERIFIED",
        "MOBILE_ANALYSIS_ENABLED",
        "MOBILE_HIGHLIGHTS_ENABLED",
        "MOBILE_HIGHLIGHT_REANALYSIS_ENABLED",
    ):
        assert values[gate] == "false"
    for secret in (
        "DASHSCOPE_API_KEY",
        "LLM_API_KEY",
        "ALIYUN_ACCESS_KEY_ID",
        "ALIYUN_ACCESS_KEY_SECRET",
    ):
        assert values[secret] == ""


def test_every_profile_key_is_a_real_setting():
    fields = {name.upper() for name in Settings.model_fields}
    unknown = [key for key in parse(PROFILE) if key not in fields]
    assert unknown == []


def test_profile_resolves_isolated_paths_and_legacy_services_off(monkeypatch, tmp_path):
    settings, raw = load_settings(monkeypatch, tmp_path)
    shared = parse(SHARED)
    assert settings.database_path == tmp_path / "data" / raw["DATABASE_NAME"]
    assert settings.database_path != Path("./data/pocket48.sqlite3")
    assert raw["DATABASE_NAME"] != shared["DATABASE_NAME"]
    assert raw["DATA_DIR"] != shared["DATA_DIR"]
    assert raw["MAINTENANCE_DIR"] not in (shared["DATA_DIR"], "/run/pocket48-summarizer")
    assert raw["APP_PORT"] != shared["APP_PORT"]
    root = tmp_path / "run"
    for path in (
        settings.worker_maintenance_path,
        settings.clip_maintenance_path,
        settings.worker_ready_path,
        settings.worker_operation_lock_path,
        settings.clip_operation_lock_path,
    ):
        assert path.parent == root
    assert settings.app_port == int(raw["APP_PORT"])
    assert settings.mobile_api_enabled and settings.auth_required
    assert settings.dashscope_asr_model == "paraformer-v2"
    assert not settings.mobile_analysis_enabled
    assert not any(
        (
            settings.enable_worker,
            settings.enable_clipper,
            settings.enable_ai_covers,
            settings.annual_report_enabled,
            settings.flip_report_enabled,
        )
    )


def test_profile_initializes_database_only_in_isolated_location(monkeypatch, tmp_path):
    settings, raw = load_settings(monkeypatch, tmp_path)
    settings.prepare_directories()
    Database(settings.database_path).initialize()
    assert settings.database_path.is_file()
    assert settings.database_path.name == raw["DATABASE_NAME"]
    assert settings.database_path.parent == tmp_path / "data"
    assert not (tmp_path / "data" / "pocket48.sqlite3").exists()
    assert not (Path.cwd() / "data" / "pocket48.sqlite3").exists()
    with sqlite3.connect(settings.database_path) as c:
        versions = {r[0] for r in c.execute("SELECT version FROM schema_migrations")}
        tables = {
            r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    assert any(v.startswith("038") for v in versions)
    assert any(v.startswith("041") for v in versions)
    assert {
        "mobile_jobs",
        "mobile_stages",
        "mobile_summary_nodes",
        "mobile_highlight_calls",
    } <= tables


def test_shared_template_model_differs_from_mobile_requirement():
    shared = parse(SHARED)
    assert shared["DASHSCOPE_ASR_MODEL"] == "fun-asr"
    assert "MOBILE_API_ENABLED" not in shared


# ---- preflight on a database created by the real migrations ----


@pytest.fixture
def migrated(tmp_path) -> Path:
    path = tmp_path / "data" / "mobile-integration.sqlite3"
    Database(path).initialize()
    return path


def preflight(*args, cwd=None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(PREFLIGHT), *map(str, args)],
        capture_output=True,
        text=True,
        cwd=cwd,
        check=False,
    )


def _job(c, state="completed", lease=None, jid="job_1"):
    c.execute(
        """INSERT INTO mobile_jobs(id,owner_id,upload_id,source_json,audio_json,options_json,
        state,modules_json,created_ms,updated_ms,next_run_ms,lease_owner,lease_until_ms)
        VALUES(?,?,?,?,?,?,?,?,1,1,1,?,?)""",
        (
            jid, "u1", "up_" + jid, "{}", "{}", "{}", state, "{}",
            "w" if lease else None, lease,
        ),
    )


def _stage(c, submit_state, stage="transcribing", jid="job_1"):
    c.execute(
        """INSERT INTO mobile_stages(job_id,stage,attempt,input_digest,adapter_version,
        submit_state,started_ms) VALUES(?,?,1,'d','v',?,1)""",
        (jid, stage, submit_state),
    )


def _node(c, state, jid="job_1"):
    c.execute(
        """INSERT INTO mobile_summary_nodes(job_id,version,level,node_index,input_digest,
        start_ms,end_ms,state,payload_json) VALUES(?,1,0,0,'d',0,10,?,?)""",
        (jid, state, "{}" if state == "done" else None),
    )


def _call(c, state, jid="job_1"):
    c.execute(
        """INSERT INTO mobile_highlight_calls(job_id,scan_digest,block_no,attempt,run_no,epoch,
        state,reserved,started_ms) VALUES(?,'s',0,1,1,0,?,0,1)""",
        (jid, state),
    )


def seed(path: Path, fn) -> None:
    with sqlite3.connect(path) as c:
        c.execute("PRAGMA foreign_keys=OFF")
        fn(c)


def test_preflight_clean_migrated_database_is_safe(migrated):
    result = preflight(migrated)
    assert result.returncode == 0, result.stderr
    assert "mobile_summary_nodes_calling_or_unknown=0" in result.stdout
    assert "mobile_highlight_calls_calling_or_unknown=0" in result.stdout


@pytest.mark.parametrize(
    "fn",
    [
        lambda c: _job(c, "transcribing"),
        lambda c: _job(c, "completed", lease=4_102_444_800_000),
        lambda c: (_job(c, "completed"), _stage(c, "submitted")),
        lambda c: (_job(c, "failed"), _stage(c, "unknown", "summarizing")),
        # Terminal jobs can still own unresolved model requests (11.4).
        lambda c: (_job(c, "completed"), _node(c, "calling")),
        lambda c: (_job(c, "partial_failed"), _node(c, "unknown")),
        lambda c: (_job(c, "completed"), _call(c, "calling")),
        lambda c: (_job(c, "cancelled"), _call(c, "unknown")),
    ],
)
def test_preflight_blocks_active_leased_and_unresolved_calls(migrated, fn):
    seed(migrated, fn)
    result = preflight(migrated)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "NOT SAFE" in result.stderr


@pytest.mark.parametrize(
    "fn",
    [
        lambda c: (_job(c, "completed"), _stage(c, "completed")),
        lambda c: (_job(c, "completed"), _node(c, "done")),
        lambda c: (_job(c, "completed"), _node(c, "failed")),
        lambda c: (_job(c, "completed"), _call(c, "done")),
        lambda c: (_job(c, "completed"), _call(c, "failed")),
    ],
)
def test_preflight_allows_resolved_history(migrated, fn):
    seed(migrated, fn)
    assert preflight(migrated).returncode == 0


def test_preflight_output_has_counts_only(migrated):
    seed(migrated, lambda c: (_job(c, "completed"), _node(c, "unknown")))
    result = preflight(migrated)
    assert result.returncode == 2
    assert "job_1" not in result.stdout + result.stderr
    assert "mobile_summary_nodes_calling_or_unknown=1" in result.stdout


def test_preflight_missing_database_is_unsafe_unless_first_deploy(tmp_path):
    missing = tmp_path / "wrong-path" / "pocket48.sqlite3"
    assert preflight(missing).returncode == 3
    first = preflight(missing, "--first-deploy")
    assert first.returncode == 0
    assert "first deploy" in first.stdout


def test_preflight_empty_or_foreign_file_is_wrong_path_not_first_deploy(tmp_path):
    empty = tmp_path / "empty.sqlite3"
    empty.write_bytes(b"")
    assert preflight(empty).returncode == 3
    assert preflight(empty, "--first-deploy").returncode == 0
    foreign = tmp_path / "foreign.sqlite3"
    with sqlite3.connect(foreign) as c:
        c.execute("CREATE TABLE unrelated(x)")
    assert preflight(foreign).returncode == 3


def test_preflight_first_deploy_flag_does_not_hide_existing_work(migrated):
    seed(migrated, lambda c: (_job(c, "completed"), _call(c, "calling")))
    assert preflight(migrated, "--first-deploy").returncode == 2


def test_preflight_corrupt_database_fails_closed(tmp_path):
    corrupt = tmp_path / "corrupt.sqlite3"
    corrupt.write_bytes(b"this is not a sqlite database " * 200)
    assert preflight(corrupt).returncode == 3
    assert preflight(corrupt, "--first-deploy").returncode == 3


def test_preflight_damaged_pages_fail_closed(migrated):
    # Keep the 100-byte SQLite header so the file still opens, but destroy the schema pages.
    data = bytearray(migrated.read_bytes())
    data[100:] = b"\xff" * (len(data) - 100)
    migrated.write_bytes(bytes(data))
    # The database runs in WAL mode; stale sidecars would mask the damaged main file.
    for suffix in ("-wal", "-shm"):
        Path(str(migrated) + suffix).unlink(missing_ok=True)
    assert preflight(migrated).returncode == 3


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")
def test_preflight_unreadable_database_fails_closed(migrated):
    migrated.chmod(0o000)
    try:
        assert preflight(migrated).returncode == 3
    finally:
        migrated.chmod(0o600)


def test_preflight_pre_039_database_without_later_tables_is_not_blocked(migrated):
    with sqlite3.connect(migrated) as c:
        c.execute("DROP TABLE mobile_highlight_calls")
        c.execute("DROP TABLE mobile_summary_nodes")
    result = preflight(migrated)
    assert result.returncode == 0
    assert "mobile_highlight_calls_calling_or_unknown=absent" in result.stdout


def test_preflight_usage_errors(tmp_path):
    assert preflight().returncode == 64
    assert preflight("--bogus", tmp_path / "x").returncode == 64
