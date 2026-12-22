#!/usr/bin/env python3
"""Consistency gate for the single public production domain source.

Reads deploy/domain.env and verifies every current deployment surface (Caddy,
env template, deploy/rollback health checks, workflow default URL, manual
deploy command and ops docs) agrees with it. Historical and intentionally
retained product strings are outside this gate; these active files must not
hardcode the retired host.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

RETIRED_HOST = "p48.ruokezhang.com"
DOMAIN_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$")
URL_RE = re.compile(r"^https://([A-Za-z0-9][A-Za-z0-9.-]*[A-Za-z0-9])(?::([0-9]{1,5}))?$")
ACTIVE_FILES = (
    "deploy/domain.env",
    "deploy/Caddyfile",
    "deploy/app.env.example",
    "scripts/deploy-common.sh",
    "scripts/github-actions-deploy-command.sh",
    "scripts/install-server.sh",
    "scripts/traffic_report.py",
    ".github/workflows/deploy-production.yml",
)


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(f"{path}: malformed line without '='")
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError(f"{path}: invalid key {key!r}")
        values[key] = value
    return values


def check(root: Path) -> list[str]:
    errors: list[str] = []
    domain_env = root / "deploy" / "domain.env"
    if not domain_env.is_file():
        return [f"missing {domain_env.relative_to(root)}"]
    try:
        values = parse_env_file(domain_env)
    except ValueError as exc:
        return [str(exc)]
    domain = values.get("PUBLIC_DOMAIN", "")
    base_url = values.get("PUBLIC_BASE_URL", "")
    if not DOMAIN_RE.fullmatch(domain):
        errors.append("deploy/domain.env PUBLIC_DOMAIN is not a bare hostname")
    match = URL_RE.fullmatch(base_url)
    if not match:
        errors.append("deploy/domain.env PUBLIC_BASE_URL must be https://<host>[:port]")
    elif match.group(1) != domain:
        errors.append("deploy/domain.env PUBLIC_BASE_URL host differs from PUBLIC_DOMAIN")
    elif match.group(2) is not None and not 1 <= int(match.group(2)) <= 65535:
        errors.append("deploy/domain.env PUBLIC_BASE_URL port out of range")

    for relative in ACTIVE_FILES:
        path = root / relative
        if not path.is_file():
            errors.append(f"missing active deployment file: {relative}")
            continue
        text = path.read_text(encoding="utf-8")
        if RETIRED_HOST in text:
            errors.append(f"{relative} still contains retired host {RETIRED_HOST}")

    caddyfile = (root / "deploy/Caddyfile").read_text(encoding="utf-8")
    first_site_line = next(
        (line.strip() for line in caddyfile.splitlines() if line.strip() and not line.strip().startswith("#")),
        "",
    )
    if domain and first_site_line != f"{{$PUBLIC_DOMAIN:{domain}}} {{":
        errors.append(
            "deploy/Caddyfile site block must use {$PUBLIC_DOMAIN:<canonical-domain>}"
        )

    env_example = (root / "deploy/app.env.example").read_text(encoding="utf-8")
    trusted = re.search(r"^TRUSTED_HOSTS=(.+)$", env_example, re.MULTILINE)
    if not trusted:
        errors.append("deploy/app.env.example missing TRUSTED_HOSTS")
    else:
        hosts = [host.strip() for host in trusted.group(1).split(",") if host.strip()]
        if domain not in hosts:
            errors.append("deploy/app.env.example TRUSTED_HOSTS missing canonical domain")
        if "*" in hosts:
            errors.append("deploy/app.env.example TRUSTED_HOSTS must not contain *")

    workflow = (root / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8")
    if base_url and f"https://{domain}" not in workflow:
        errors.append("deploy-production.yml does not reference canonical base URL")
    if "vars.PRODUCTION_URL" not in workflow:
        errors.append("deploy-production.yml must allow PRODUCTION_URL repository variable")

    readme = (root / "deploy/README.md").read_text(encoding="utf-8")
    if domain and domain not in readme:
        errors.append("deploy/README.md does not document canonical domain")
    for line_no, line in enumerate(readme.splitlines(), start=1):
        if RETIRED_HOST in line and not any(
            word in line for word in ("历史", "兼容", "legacy", "Legacy", "historical")
        ):
            errors.append(
                f"deploy/README.md:{line_no} uses retired host {RETIRED_HOST} "
                "outside a historical note"
            )
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="repository root",
    )
    args = parser.parse_args(argv)
    errors = check(args.root)
    if errors:
        for error in errors:
            print(f"FAIL: {error}", file=sys.stderr)
        return 1
    values = parse_env_file(args.root / "deploy/domain.env")
    print(
        "OK: deployment domain configuration is consistent: "
        f"{values['PUBLIC_DOMAIN']} ({values['PUBLIC_BASE_URL']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
