from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

import pytest

from pocket48_summarizer.config import Settings

ROOT = Path(__file__).parents[1]
PROFILE = ROOT / "deploy" / "mobile-integration.env.example"
PREFLIGHT = ROOT / "scripts" / "mobile-preflight.sh"


def parse(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            key, _, value = line.partition("=")
            values[key] = value
    return values


def test_integration_profile_pins_mobile_model_and_keeps_paid_gates_off():
    values = parse(PROFILE)
    assert values["DASHSCOPE_ASR_MODEL"] == "paraformer-v2"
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


def test_integration_profile_loads_as_settings(monkeypatch, tmp_path):
    for key in parse(PROFILE):
        monkeypatch.delenv(key, raising=False)
    values = {k: v for k, v in parse(PROFILE).items() if v != ""}
    values["DATABASE_PATH"] = str(tmp_path / "x.sqlite3")
    env = tmp_path / "profile.env"
    env.write_text("\n".join(f"{k}={v}" for k, v in values.items()))
    settings = Settings(_env_file=env)
    assert settings.mobile_api_enabled and settings.auth_required
    assert settings.dashscope_asr_model == "paraformer-v2"
    assert not settings.mobile_analysis_enabled


def test_shared_template_model_differs_from_mobile_requirement():
    shared = parse(ROOT / "deploy" / "app.env.example")
    assert shared["DASHSCOPE_ASR_MODEL"] == "fun-asr"
    assert "MOBILE_API_ENABLED" not in shared


def make_db(path: Path, job_state: str | None, stage_state: str | None) -> None:
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE mobile_jobs(id, state, lease_until_ms)")
        c.execute("CREATE TABLE mobile_stages(job_id, submit_state)")
        if job_state:
            c.execute("INSERT INTO mobile_jobs VALUES('j',?,NULL)", (job_state,))
        if stage_state:
            c.execute("INSERT INTO mobile_stages VALUES('j',?)", (stage_state,))


def preflight(path: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(PREFLIGHT), str(path)], capture_output=True, text=True
    )


@pytest.mark.parametrize(
    ("job", "stage", "code"),
    [
        ("completed", "completed", 0),
        (None, None, 0),
        ("transcribing", "submitted", 2),
        ("completed", "unknown", 2),
        ("queued", None, 2),
    ],
)
def test_preflight_blocks_active_or_unknown_work(tmp_path, job, stage, code):
    db = tmp_path / "db.sqlite3"
    make_db(db, job, stage)
    assert preflight(db).returncode == code


def test_preflight_missing_database_is_safe(tmp_path):
    assert preflight(tmp_path / "none.sqlite3").returncode == 0
