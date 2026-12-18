"""PCR: pytest isolation and production Web DB zero-side-effect regression."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from pocket48_summarizer.app import create_app
from pocket48_summarizer.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[1]
PROD_DB = REPO_ROOT / "data" / "pocket48.sqlite3"


def test_pytest_environment_isolated_before_business_imports():
    env_file = Path(os.environ["POCKET48_ENV_FILE"]).resolve()
    assert env_file != (REPO_ROOT / ".env").resolve()
    assert env_file.is_file()
    assert "/p48-pytest-isolated-" in str(env_file.parent)

    settings = Settings()
    data_dir = settings.data_dir.resolve()
    assert data_dir != (REPO_ROOT / "data").resolve()
    assert data_dir.is_dir()
    assert data_dir.is_relative_to(env_file.parent)
    # Maintenance paths derive under the isolated data dir when MAINTENANCE_DIR
    # is not set, so no repository maintenance path can be touched.
    assert settings.maintenance_dir is None
    assert settings.worker_maintenance_path.resolve().is_relative_to(env_file.parent)
    assert settings.mobile_worker_lock_path.resolve().is_relative_to(env_file.parent)
    assert settings.database_path.resolve() == data_dir / "pytest-isolated.sqlite3"

    assert Path(Settings.model_config["env_file"]).resolve() == env_file
    assert "DATABASE_NAME=pytest-isolated.sqlite3" in env_file.read_text(
        encoding="utf-8"
    )


def _subprocess_env() -> dict[str, str]:
    return {
        **os.environ,
        "PYTHONPATH": str(REPO_ROOT / "src"),
        "PYTHONUNBUFFERED": "1",
    }


def test_import_app_never_reads_repo_env_or_touches_production_db(
    production_db_baseline, production_db_snapshot
):
    script = r"""
import json, os, sys
opened = []
def hook(event, args):
    if event == "open":
        p = args[0]
        if isinstance(p, (str, bytes, os.PathLike)):
            try:
                opened.append(os.path.abspath(os.fsdecode(p)))
            except Exception:
                pass
sys.addaudithook(hook)
import pocket48_summarizer.app as mod
import_before = list(opened)
module_app_present = "app" in mod.__dict__
asgi_app = mod.app
print(json.dumps({
    "module_app_present": module_app_present,
    "import_opened": import_before,
    "all_opened": opened,
    "asgi_type": type(asgi_app).__name__,
    "has_create_app": callable(mod.create_app),
}))
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    repo_env = str((REPO_ROOT / ".env").resolve())
    repo_data = str((REPO_ROOT / "data").resolve()) + os.sep
    opened = payload["all_opened"]
    assert payload["module_app_present"] is False
    assert payload["has_create_app"] is True
    assert payload["asgi_type"] == "FastAPI"
    assert all(path != repo_env for path in opened)
    assert all(not path.startswith(repo_data) for path in opened)
    assert production_db_snapshot() == production_db_baseline


def test_create_app_uses_explicit_temp_dir_and_migration_044(
    tmp_path, production_db_baseline, production_db_snapshot
):
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        maintenance_dir=tmp_path / "run",
        ffmpeg_path=sys.executable,
        enable_worker=False,
        auth_required=True,
        mobile_api_enabled=True,
        mobile_oss_verified=False,
        aliyun_access_key_id="test-id",
        aliyun_access_key_secret="test-secret",
        aliyun_oss_endpoint="https://oss-cn-beijing.aliyuncs.com",
        aliyun_oss_bucket="test-bucket",
        dashscope_api_key="test-dashscope",
        llm_base_url="https://llm.example/v1",
        llm_api_key="test-llm",
        llm_model="test-model",
        external_retry_attempts=1,
    )
    app = create_app(settings)
    assert type(app).__name__ == "FastAPI"
    db_path = settings.database_path.resolve()
    assert db_path.is_file()
    assert db_path != PROD_DB.resolve()
    assert tmp_path.resolve() in db_path.parents
    with sqlite3.connect(db_path) as connection:
        versions = {
            row[0]
            for row in connection.execute(
                "SELECT version FROM schema_migrations"
            ).fetchall()
        }
        assert "044_mobile_g4b_one_job_gate.sql" in versions
        rows = connection.execute("SELECT * FROM mobile_g4b_authorization").fetchall()
    assert rows == [(1, "g4b-one-job-v1", "available", None, None, None, 0, 0)]
    assert production_db_snapshot() == production_db_baseline


def test_production_db_fingerprint_unchanged(
    production_db_baseline, production_db_snapshot
):
    current = production_db_snapshot()
    assert current["protected_db"]["path"] == str(PROD_DB.resolve())
    assert current == production_db_baseline
