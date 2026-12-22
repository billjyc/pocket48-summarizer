#!/usr/bin/env python3
"""Portable SQLite online backup with integrity checks and shared op lock."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path


def _database_path(profile: str) -> str:
    if os.environ.get("POCKET48_DATABASE"):
        return os.environ["POCKET48_DATABASE"]
    data_dir = os.environ.get("DATA_DIR", "")
    database_name = os.environ.get("DATABASE_NAME", "")
    if data_dir and database_name:
        return str(Path(data_dir) / database_name)
    if profile == "mobile":
        raise SystemExit(
            "Cannot resolve mobile database path: DATA_DIR/DATABASE_NAME missing."
        )
    return "/var/lib/pocket48-summarizer/pocket48.sqlite3"


def main() -> int:
    profile = os.environ.get("POCKET48_DEPLOY_PROFILE", "legacy").lower()
    database = Path(_database_path(profile))
    backup_dir = Path(
        os.environ.get("POCKET48_BACKUP_DIR")
        or (
            "/var/backups/pocket48-mobile"
            if profile == "mobile"
            else "/var/backups/pocket48-summarizer"
        )
    )
    retention_days = int(os.environ.get("POCKET48_BACKUP_RETENTION_DAYS", "14"))
    if not database.is_file():
        return 0
    backup_dir.mkdir(parents=True, exist_ok=True)
    lock_file = Path(
        os.environ.get("POCKET48_OPERATION_LOCK")
        or (
            "/run/pocket48-mobile/ops-operation.lock"
            if profile == "mobile"
            else "/run/pocket48-summarizer/ops-operation.lock"
        )
    )
    try:
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(lock_file, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        lock_file = backup_dir / ".ops-operation.lock"
        lock_fd = os.open(lock_file, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError:
        print(
            "Backup refused: another restore/deploy/backup operation is active.",
            file=sys.stderr,
        )
        return 1
    timestamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    temporary = backup_dir / f".pocket48-{timestamp}.sqlite3.tmp"
    destination = backup_dir / f"pocket48-{timestamp}.sqlite3"
    marker_temporary = backup_dir / ".last-success.json.tmp"
    marker = backup_dir / "last-success.json"
    try:
        temporary.unlink(missing_ok=True)
        source = sqlite3.connect(database, timeout=10)
        try:
            source.execute("PRAGMA busy_timeout = 10000")
            target = sqlite3.connect(temporary)
            try:
                source.backup(target)
                check = target.execute("PRAGMA integrity_check").fetchone()
                if not check or check[0] != "ok":
                    print("Backup integrity check failed.", file=sys.stderr)
                    return 1
                foreign_keys = target.execute(
                    "PRAGMA foreign_key_check"
                ).fetchall()
                if foreign_keys:
                    print("Backup foreign key check failed.", file=sys.stderr)
                    return 1
            finally:
                target.close()
        finally:
            source.close()
        size_bytes = temporary.stat().st_size
        if size_bytes <= 0:
            print("Backup file is empty.", file=sys.stderr)
            return 1
        digest = hashlib.sha256()
        with temporary.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        sha256 = digest.hexdigest()
        finished_ms = time.time_ns() // 1_000_000
        os.chmod(temporary, 0o600)
        fd = os.open(temporary, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, destination)
        payload = {
            "finished_ms": finished_ms,
            "filename": destination.name,
            "size_bytes": size_bytes,
            "sha256": sha256,
            "integrity": "ok",
        }
        marker_temporary.write_text(
            json.dumps(payload, separators=(",", ":")) + "\n", encoding="utf-8"
        )
        os.chmod(marker_temporary, 0o600)
        fd = os.open(marker_temporary, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(marker_temporary, marker)
        cutoff = time.time() - retention_days * 86400
        for item in backup_dir.glob("pocket48-*.sqlite3"):
            try:
                if item.stat().st_mtime < cutoff:
                    item.unlink()
            except OSError:
                pass
        return 0
    finally:
        for leftover in (temporary, marker_temporary):
            try:
                leftover.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(lock_fd)


if __name__ == "__main__":
    raise SystemExit(main())
