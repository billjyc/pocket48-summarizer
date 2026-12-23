"""Audited operator interface for G4-B multi-batch mobile authorization grants.

Examples (dry-run unless --confirm):
  python scripts/mobile_authorize.py --env-file /etc/pocket48-mobile/app.env status
  python scripts/mobile_authorize.py --env-file /etc/pocket48-mobile/app.env issue \
      --scope analysis,highlights --max-budget-cny 5 \
      --authorization-reference "CHANGE-2026-..." --operator owner \
      --expires-in-hours 24 --idempotency-key "g4b-2026-...-1" --confirm
  python scripts/mobile_authorize.py --env-file /etc/pocket48-mobile/app.env revoke \
      --grant-id grant_... --operator owner --reason "..." --confirm

Never prints credentials or object keys. Issuance is bounded by the authoritative
budget ledger and the global CNY 5 single-task ceiling; restore-safety gate blocks issuance.
"""

from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal, InvalidOperation

from pocket48_summarizer.config import MAX_MOBILE_BUDGET_CNY, Settings
from pocket48_summarizer.db import Database
from pocket48_summarizer.mobile.authorization import (
    MAX_GRANT_TTL_MS,
    GrantRefused,
    GrantScope,
    grant_status,
    issue_grant,
    now_ms,
    revoke_grant,
)


def _settings(path: str | None) -> Settings:
    return Settings(_env_file=path) if path else Settings()


def _budget_micros(raw: str) -> int:
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise GrantRefused(422, "grant_budget_invalid", "预算金额格式错误") from exc
    micros = value * Decimal(1_000_000)
    if micros != micros.to_integral_value() or micros <= 0:
        raise GrantRefused(422, "grant_budget_invalid", "预算金额必须为正且最多 6 位小数")
    result = int(micros)
    if result > int(MAX_MOBILE_BUDGET_CNY * 1_000_000):
        raise GrantRefused(422, "grant_budget_invalid", "单次授权预算不得超过全局 ¥5 上限")
    return result


def _print(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", help="optional .env/app.env file for Settings")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="show legacy row, grants and audit events")

    issue = sub.add_parser("issue", help="issue one new authorization batch")
    issue.add_argument(
        "--scope",
        required=True,
        help="comma-separated features: analysis,highlights,highlight_reanalysis",
    )
    issue.add_argument("--max-budget-cny", required=True)
    issue.add_argument("--authorization-reference", required=True)
    issue.add_argument("--operator", required=True)
    issue.add_argument("--expires-in-hours", type=float, required=True)
    issue.add_argument("--idempotency-key", required=True)
    issue.add_argument("--confirm", action="store_true")

    revoke = sub.add_parser("revoke", help="revoke an available authorization batch")
    revoke.add_argument("--grant-id", required=True)
    revoke.add_argument("--operator", required=True)
    revoke.add_argument("--reason", required=True)
    revoke.add_argument("--confirm", action="store_true")

    args = parser.parse_args(argv)
    try:
        settings = _settings(args.env_file)
        database = Database(settings.database_path)
        if args.command == "status":
            _print(grant_status(database))
            return 0
        if args.command == "issue":
            scope = GrantScope.from_features(args.scope.split(","))
            max_budget_micros = _budget_micros(args.max_budget_cny)
            hours = args.expires_in_hours
            if hours <= 0 or hours * 3_600_000 > MAX_GRANT_TTL_MS:
                raise GrantRefused(422, "grant_expiry_invalid", "授权有效期不合法")
            at = now_ms()
            expires_ms = at + int(hours * 3_600_000)
            if not args.confirm:
                _print(
                    {
                        "dry_run": True,
                        "action": "issue",
                        "database_path": str(settings.database_path),
                        "scope": scope.as_dict(),
                        "max_budget_micros": max_budget_micros,
                        "authorization_reference": args.authorization_reference,
                        "operator": args.operator,
                        "expires_ms": expires_ms,
                        "idempotency_key": args.idempotency_key,
                        "note": "pass --confirm to create the grant",
                    }
                )
                return 0
            result = issue_grant(
                database,
                settings,
                scope=scope,
                authorization_reference=args.authorization_reference,
                max_budget_micros=max_budget_micros,
                created_by=args.operator,
                expires_ms=expires_ms,
                issue_key=args.idempotency_key,
                at_ms=at,
            )
            _print(result)
            return 0
        if args.command == "revoke":
            if not args.confirm:
                _print(
                    {
                        "dry_run": True,
                        "action": "revoke",
                        "database_path": str(settings.database_path),
                        "grant_id": args.grant_id,
                        "operator": args.operator,
                        "reason": args.reason,
                        "note": "pass --confirm to revoke the grant",
                    }
                )
                return 0
            _print(
                revoke_grant(
                    database,
                    grant_id=args.grant_id,
                    revoked_by=args.operator,
                    reason=args.reason,
                    at_ms=now_ms(),
                )
            )
            return 0
        return 2
    except GrantRefused as exc:
        print(f"REFUSED: {exc.code}: {exc.message}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
