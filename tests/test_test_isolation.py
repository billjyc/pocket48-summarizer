"""pytest isolation and production Web DB zero-side-effect regression."""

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
HOSTILE_DATA = "/tmp/hostile-production-data"
HOSTILE_DB_NAME = "production.sqlite3"
HOSTILE_MAINTENANCE = "/tmp/hostile-production-maintenance"


def test_pytest_environment_isolated_before_business_imports():
    env_file = Path(os.environ["POCKET48_ENV_FILE"]).resolve()
    assert env_file != (REPO_ROOT / ".env").resolve()
    assert env_file.is_file()
    assert "/p48-pytest-isolated-" in str(env_file.parent)

    env_file_text = env_file.read_text(encoding="utf-8")
    assert "DATA_DIR=" in env_file_text
    assert "DATABASE_NAME=pytest-isolated.sqlite3" in env_file_text
    assert "MAINTENANCE_DIR=" in env_file_text

    settings = Settings()
    data_dir = settings.data_dir.resolve()
    maintenance_dir = settings.maintenance_dir.resolve()
    assert data_dir != (REPO_ROOT / "data").resolve()
    assert maintenance_dir != (REPO_ROOT / "run").resolve()
    assert data_dir.is_dir()
    assert maintenance_dir.is_dir()
    assert data_dir.is_relative_to(env_file.parent)
    assert maintenance_dir.is_relative_to(env_file.parent)
    assert settings.database_path.resolve() == data_dir / "pytest-isolated.sqlite3"
    assert settings.worker_maintenance_path.resolve().is_relative_to(env_file.parent)
    assert settings.mobile_worker_lock_path.resolve().is_relative_to(env_file.parent)
    assert Path(Settings.model_config["env_file"]).resolve() == env_file


def test_explicit_data_dir_keeps_tmp_semantics_under_isolated_env(tmp_path):
    assert Path(os.environ["MAINTENANCE_DIR"]).resolve() != tmp_path.resolve()
    settings = Settings(_env_file=None, data_dir=tmp_path)
    assert settings.data_dir.resolve() == tmp_path.resolve()
    assert settings.maintenance_dir is None
    assert settings.worker_maintenance_path.resolve().is_relative_to(tmp_path.resolve())
    assert settings.mobile_worker_lock_path.resolve().is_relative_to(tmp_path.resolve())
    assert settings.database_path.resolve().is_relative_to(tmp_path.resolve())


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
asgi_app_again = mod.app
asgi_app_getattr = getattr(mod, "app")
print(json.dumps({
    "module_app_present": module_app_present,
    "import_opened": import_before,
    "all_opened": opened,
    "asgi_type": type(asgi_app).__name__,
    "same_instance": asgi_app is asgi_app_again is asgi_app_getattr,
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
    assert payload["same_instance"] is True
    assert all(path != repo_env for path in opened)
    assert all(not path.startswith(repo_data) for path in opened)
    assert production_db_snapshot() == production_db_baseline


def test_hostile_inherited_env_is_overridden_before_business_imports(
    production_db_baseline, production_db_snapshot
):
    assert not Path(HOSTILE_DATA).exists()
    assert not Path(HOSTILE_MAINTENANCE).exists()
    script = r"""
import importlib.util, json, os, sys
from pathlib import Path
repo = Path(os.environ["P48_TEST_REPO_ROOT"])
timeline = []
def hook(event, args):
    if event == "import":
        name = args[0]
        if isinstance(name, str) and name.startswith("pocket48_summarizer"):
            timeline.append({
                "module": name,
                "data_dir": os.environ.get("DATA_DIR"),
                "database_name": os.environ.get("DATABASE_NAME"),
                "maintenance_dir": os.environ.get("MAINTENANCE_DIR"),
            })
sys.addaudithook(hook)
spec = importlib.util.spec_from_file_location(
    "_p48_conftest_probe", repo / "tests" / "conftest.py"
)
conftest = importlib.util.module_from_spec(spec)
spec.loader.exec_module(conftest)
from pocket48_summarizer.config import Settings
from pocket48_summarizer.db import Database
settings = Settings()
settings.prepare_directories()
database = Database(settings.database_path)
database.initialize()
paths = {
    "data_dir": str(settings.data_dir.resolve()),
    "database_path": str(settings.database_path.resolve()),
    "maintenance_dir": str(settings.maintenance_dir.resolve()),
    "worker_maintenance_path": str(settings.worker_maintenance_path.resolve()),
    "mobile_worker_lock_path": str(settings.mobile_worker_lock_path.resolve()),
    "clip_operation_lock_path": str(settings.clip_operation_lock_path.resolve()),
    "room_voice_monitor_ready_path": str(
        settings.room_voice_monitor_ready_path.resolve()
    ),
}
print(json.dumps({
    "env": {
        "DATA_DIR": os.environ.get("DATA_DIR"),
        "DATABASE_NAME": os.environ.get("DATABASE_NAME"),
        "MAINTENANCE_DIR": os.environ.get("MAINTENANCE_DIR"),
    },
    "paths": paths,
    "timeline": timeline,
    "db_exists": settings.database_path.is_file(),
    "migrations": __import__("sqlite3").connect(settings.database_path)
        .execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0],
}))
"""
    env = _subprocess_env()
    env.pop("POCKET48_TEST_EVIDENCE_DIR", None)
    env.update(
        {
            "P48_TEST_REPO_ROOT": str(REPO_ROOT),
            "DATA_DIR": HOSTILE_DATA,
            "DATABASE_NAME": HOSTILE_DB_NAME,
            "MAINTENANCE_DIR": HOSTILE_MAINTENANCE,
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    env_values = payload["env"]
    paths = {k: Path(v).resolve() for k, v in payload["paths"].items()}
    env_data_dir = Path(env_values["DATA_DIR"]).resolve()
    env_maintenance_dir = Path(env_values["MAINTENANCE_DIR"]).resolve()
    isolated_root = env_data_dir.parent

    assert env_data_dir == isolated_root / "data"
    assert env_values["DATABASE_NAME"] == "pytest-isolated.sqlite3"
    assert env_maintenance_dir == isolated_root / "run"
    assert "/p48-pytest-isolated-" in str(isolated_root)
    assert payload["db_exists"] is True
    assert payload["migrations"] == 45

    assert paths["data_dir"] == isolated_root / "data"
    assert paths["database_path"] == isolated_root / "data" / "pytest-isolated.sqlite3"
    assert paths["maintenance_dir"] == isolated_root / "run"
    for key in (
        "data_dir",
        "database_path",
        "maintenance_dir",
        "worker_maintenance_path",
        "mobile_worker_lock_path",
        "clip_operation_lock_path",
        "room_voice_monitor_ready_path",
    ):
        assert paths[key].is_relative_to(isolated_root), (key, paths[key])
        assert not str(paths[key]).startswith(HOSTILE_DATA)
        assert not str(paths[key]).startswith(HOSTILE_MAINTENANCE)

    assert payload["timeline"], "no pocket48_summarizer import observed"
    for event in payload["timeline"]:
        assert event["data_dir"] == env_values["DATA_DIR"]
        assert event["database_name"] == "pytest-isolated.sqlite3"
        assert event["maintenance_dir"] == env_values["MAINTENANCE_DIR"]

    assert not Path(HOSTILE_DATA).exists()
    assert not Path(HOSTILE_MAINTENANCE).exists()
    assert not Path(HOSTILE_DATA, HOSTILE_DB_NAME).exists()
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
        assert "045_mobile_upload_cleanup_recheck.sql" in versions
        rows = connection.execute("SELECT * FROM mobile_g4b_authorization").fetchall()
    assert rows == [(1, "g4b-one-job-v1", "available", None, None, None, 0, 0)]
    assert production_db_snapshot() == production_db_baseline


def test_production_db_fingerprint_unchanged(
    production_db_baseline, production_db_snapshot
):
    current = production_db_snapshot()
    assert current["protected_db"]["path"] == str(PROD_DB.resolve())
    assert current == production_db_baseline
