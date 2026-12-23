from __future__ import annotations

import hashlib
import json
import os
import pwd
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

# ---------------------------------------------------------------------------
# EARLY TEST ISOLATION: must run before importing any pocket48_summarizer module.
# pytest loads conftest.py before collecting/importing test modules, so this
# prevents Settings()/create_app() from reading the repository .env or touching
# the real ./data/pocket48.sqlite3 production Web database.
# ---------------------------------------------------------------------------
_REPO_ROOT = Path(__file__).resolve().parents[1]
_ISOLATED_ROOT = Path(tempfile.mkdtemp(prefix="p48-pytest-isolated-"))
_ISOLATED_DATA = _ISOLATED_ROOT / "data"
_ISOLATED_RUN = _ISOLATED_ROOT / "run"
_ISOLATED_DATA.mkdir(parents=True, exist_ok=True)
_ISOLATED_RUN.mkdir(parents=True, exist_ok=True)
_ISOLATED_ENV_FILE = _ISOLATED_ROOT / "pytest.env"
_ISOLATED_ENV_FILE.write_text(
    "\n".join(
        [
            f"DATA_DIR={_ISOLATED_DATA}",
            f"MAINTENANCE_DIR={_ISOLATED_RUN}",
            "DATABASE_NAME=pytest-isolated.sqlite3",
            "",
        ]
    ),
    encoding="utf-8",
)
# Explicitly override inherited process env BEFORE any business module import.
# Pydantic Settings precedence is init kwargs > process env > dotenv, so
# writing only a temp env file is not enough when a shell/IDE/CI exports hostile
# path variables.
os.environ["POCKET48_ENV_FILE"] = str(_ISOLATED_ENV_FILE)
os.environ["POCKET48_TEST_ISOLATION"] = "1"
os.environ["DATA_DIR"] = str(_ISOLATED_DATA)
os.environ["DATABASE_NAME"] = "pytest-isolated.sqlite3"
os.environ["MAINTENANCE_DIR"] = str(_ISOLATED_RUN)
# Path-like Settings fields that could inherit hostile host values: clear them
# so defaults (or explicit test settings) apply; production behavior unchanged.
for _env_key in ("FFMPEG_PATH", "FFPROBE_PATH", "POCKET48_PROTECTED_DB"):
    os.environ.pop(_env_key, None)

# Evidence output may only go outside the repository; reject hostile paths.
_raw_evidence_dir = os.environ.get("POCKET48_TEST_EVIDENCE_DIR")
if _raw_evidence_dir:
    try:
        _evidence_path = Path(_raw_evidence_dir).resolve(strict=False)
    except OSError as exc:
        raise RuntimeError(
            "POCKET48_TEST_EVIDENCE_DIR cannot be resolved (FAIL CLOSED)"
        ) from exc
    if not _evidence_path.is_absolute():
        raise RuntimeError("POCKET48_TEST_EVIDENCE_DIR must be absolute (FAIL CLOSED)")
    if _REPO_ROOT == _evidence_path or _REPO_ROOT in _evidence_path.parents:
        raise RuntimeError(
            "POCKET48_TEST_EVIDENCE_DIR must not point inside the repository "
            "(FAIL CLOSED)"
        )


def _protected_db_path() -> Path:
    # Deterministic repository production Web DB path; ignore inherited
    # overrides so a hostile env var cannot redirect the guard.
    path = _REPO_ROOT / "data" / "pocket48.sqlite3"
    if not path.is_absolute():
        raise RuntimeError(
            "protected production DB path must be absolute (FAIL CLOSED)"
        )
    try:
        resolved = path.resolve(strict=False)
    except OSError as exc:
        raise RuntimeError(
            "cannot resolve protected production DB path (FAIL CLOSED)"
        ) from exc
    if not resolved.is_absolute():
        raise RuntimeError(
            "protected production DB path resolution failed (FAIL CLOSED)"
        )
    return resolved


def _file_fingerprint(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"exists": False}
    if not path.is_file():
        raise RuntimeError(
            f"protected DB path is not a regular file: {path} (FAIL CLOSED)"
        )
    stat = path.stat()
    return {
        "exists": True,
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def _tree_fingerprint(root: Path) -> dict[str, Any]:
    if not root.exists():
        return {"exists": False, "entries": []}
    if not root.is_dir():
        raise RuntimeError(
            f"protected data path is not a directory: {root} (FAIL CLOSED)"
        )
    entries: list[dict[str, Any]] = []
    for path in sorted(root.rglob("*")):
        stat = path.lstat()
        entry: dict[str, Any] = {
            "path": path.relative_to(root).as_posix(),
            "is_dir": path.is_dir(),
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
        }
        if path.is_file() and (
            "sqlite" in path.name or path.name.endswith(("-wal", "-shm"))
        ):
            entry["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        entries.append(entry)
    return {"exists": True, "path": str(root), "entries": entries}


def snapshot_production_state() -> dict[str, Any]:
    path = _protected_db_path()
    return {
        "protected_db": {
            "path": str(path),
            "file": _file_fingerprint(path),
            "wal": _file_fingerprint(Path(str(path) + "-wal")),
            "shm": _file_fingerprint(Path(str(path) + "-shm")),
        },
        "repo_data_dir": _tree_fingerprint(_REPO_ROOT / "data"),
    }


def _write_evidence(name: str, payload: Any) -> None:
    raw_target = os.environ.get("POCKET48_TEST_EVIDENCE_DIR")
    if not raw_target:
        return
    target = Path(raw_target)
    target.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, str):
        text = payload
    else:
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    (target / name).write_text(text, encoding="utf-8")


try:
    _PRODUCTION_BEFORE = snapshot_production_state()
except (OSError, RuntimeError) as exc:  # pragma: no cover - fail-closed branch
    raise RuntimeError(
        "production DB zero-side-effect protection cannot confirm real "
        f"database path (FAIL CLOSED): {exc}"
    ) from exc
_write_evidence("production-db-before.txt", _PRODUCTION_BEFORE)


def pytest_sessionfinish(session, exitstatus):
    try:
        after = snapshot_production_state()
    except (OSError, RuntimeError) as exc:
        message = (
            "PRODUCTION DB GUARD FAILED CLOSED: cannot confirm protected "
            f"database after tests: {exc}"
        )
        _write_evidence("production-db-after.txt", message)
        _write_evidence(
            "database-integrity-check.txt",
            {"unchanged": False, "error": str(exc)},
        )
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        print(message)
        return
    _write_evidence("production-db-after.txt", after)
    unchanged = after == _PRODUCTION_BEFORE
    _write_evidence(
        "database-integrity-check.txt",
        {
            "unchanged": unchanged,
            "protected_db_path_confirmed": True,
            "before": _PRODUCTION_BEFORE,
            "after": after,
        },
    )
    if not unchanged:
        message = (
            "PRODUCTION DB GUARD FAILED: production database or repository "
            "data/ directory changed during the test session (FAIL CLOSED)"
        )
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        print(message)


@pytest.fixture(scope="session")
def production_db_baseline() -> dict[str, Any]:
    return _PRODUCTION_BEFORE


@pytest.fixture(scope="session")
def production_db_snapshot():
    return snapshot_production_state


from pocket48_summarizer.config import Settings
from pocket48_summarizer.db import Database
from pocket48_summarizer.repository import JobRepository


@pytest.fixture
def isolated_traversable_tmp():
    """Independent temp root outside pytest's 0700 tmp_path chain.

    0711 allows traversal without directory enumeration. Cleanup runs even
    when a test fails.
    """
    path = Path(
        tempfile.mkdtemp(prefix="p48-isolated-restore-test-", dir="/tmp")
    )
    path.chmod(0o711)
    try:
        yield path
    finally:
        shutil.rmtree(path)


@pytest.fixture
def local_test_identity():
    """Explicit test identity for ordinary (non-root) permission tests.

    Prevents host ``pocket48`` account resolution from leaking into tests run
    by an ordinary user; real pocket48 DAC is covered by the root-only test.
    """
    return pwd.getpwuid(os.getuid()).pw_name


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        data_dir=tmp_path,
        ffmpeg_path=sys.executable,
        enable_worker=False,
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


@pytest.fixture
def repository(settings):
    settings.prepare_directories()
    database = Database(settings.database_path)
    database.initialize()
    return JobRepository(database)
