#!/usr/bin/env python3
"""Read-mostly audit of the mobile OSS test objects (AI-INT G2). Prints counts only.

Run from the instance directory (so Settings reads its .env), with the backend venv:
  python scripts/mobile_oss_audit.py [--anonymous-check] [--delete-upload UPLOAD_ID --confirm]

- HEADs every object key recorded in mobile_uploads and reports state/size/exists.
- Optionally lists the fixed mobile prefix (needs list permission; skipped if denied) and reports
  objects that the database does not know about.
- --anonymous-check issues an unsigned GET for one known object and expects 401/403 (bucket private).
- Read-only by default. --delete-upload deletes the object of exactly one upload row, only when the
  row is already discarded (deleting/deleted/rejected) or its job ended with no unresolved remote
  call, and only with --confirm. It records the deletion in the database and fails loudly on error.
  There is no bulk delete.
No keys, signed URLs, credentials or endpoints are printed; keys appear as 8-hex tags.
"""
from __future__ import annotations

import argparse
import hashlib
import sqlite3
import ssl
import sys
import urllib.error
import urllib.request

import oss2

from pocket48_summarizer.config import Settings
from pocket48_summarizer.mobile.store import PREFIX, MobileOSS


def tag(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:8]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--delete-upload")
    ap.add_argument("--confirm", action="store_true")
    ap.add_argument("--anonymous-check", action="store_true")
    args = ap.parse_args()
    settings = Settings()
    oss = MobileOSS(settings)
    bucket = oss.bucket
    db = sqlite3.connect(f"file:{settings.database_path}?mode=ro", uri=True)
    rows = db.execute("SELECT id, object_key, state, size_bytes FROM mobile_uploads").fetchall()
    known = {key for _, key, _, _ in rows}
    print(f"db_uploads={len(rows)} states={sorted({r[2] for r in rows})}")
    exists = 0
    sample_key = None
    for _id, key, state, size in rows:
        try:
            head = bucket.head_object(key)
            exists += 1
            sample_key = sample_key or key
            print(f"  {tag(key)} state={state} declared={size} oss_bytes={head.content_length} md5_hdr={'y' if head.headers.get('content-md5') else 'n'}")
        except oss2.exceptions.NoSuchKey:
            print(f"  {tag(key)} state={state} declared={size} oss=absent")
        except oss2.exceptions.OssError as exc:
            print(f"  {tag(key)} state={state} oss_error_status={exc.status}")
    print(f"objects_present_for_db_rows={exists}")
    try:
        listed = [o.key for o in oss2.ObjectIteratorV2(bucket, prefix=PREFIX, max_keys=100)]
        unknown = [k for k in listed if k not in known]
        print(f"listed_under_prefix={len(listed)} unknown_to_db={len(unknown)}")
    except oss2.exceptions.OssError as exc:
        print(f"list_not_permitted_or_failed status={exc.status}")
    if args.anonymous_check and sample_key:
        url = f"{settings.aliyun_oss_public_endpoint or settings.aliyun_oss_endpoint}".rstrip("/")
        host = url.split("://", 1)[1]
        anon = f"https://{settings.aliyun_oss_bucket}.{host}/{sample_key}"
        try:
            with urllib.request.urlopen(anon, context=ssl.create_default_context(), timeout=20) as r:
                print(f"anonymous_get_status={r.status} PUBLIC_READABLE")
                return 3
        except urllib.error.HTTPError as exc:
            print(f"anonymous_get_status={exc.code} {'PRIVATE' if exc.code in (401, 403) else 'CHECK'}")
    if args.delete_upload:
        return delete_one(settings, bucket, args.delete_upload, args.confirm)
    return 0


def delete_one(settings, bucket, upload_id: str, confirm: bool) -> int:
    rw = sqlite3.connect(settings.database_path, timeout=10)
    try:
        row = rw.execute(
            """SELECT u.object_key, u.state, j.state,
            EXISTS(SELECT 1 FROM mobile_stages s WHERE s.job_id=j.id
                   AND s.submit_state IN ('unknown','submitting','submitted'))
            FROM mobile_uploads u LEFT JOIN mobile_jobs j ON j.upload_id=u.id WHERE u.id=?""",
            (upload_id,),
        ).fetchone()
        if row is None:
            print("REFUSED: no such upload")
            return 2
        key, upload_state, job_state, unresolved = row
        if not key.startswith(PREFIX):
            print("REFUSED: object key outside the mobile prefix")
            return 2
        discarded = upload_state in ("deleting", "deleted", "rejected")
        ended = job_state in ("completed", "failed", "partial_failed", "cancelled") and not unresolved
        if not (discarded or ended):
            print(f"REFUSED: upload state={upload_state} job={job_state} unresolved={bool(unresolved)}")
            return 2
        print(f"target {tag(key)} upload_state={upload_state} job_state={job_state}")
        if not confirm:
            print("dry run; pass --confirm to delete this one object")
            return 0
        bucket.delete_object(key)
        try:
            bucket.head_object(key)
            print("delete_failed: object still present")
            return 4
        except oss2.exceptions.NoSuchKey:
            pass
        with rw:
            rw.execute(
                "UPDATE mobile_uploads SET state='deleted', revision=revision+1 WHERE id=? AND state IN ('verified','bound','deleting','rejected','deleted')",
                (upload_id,),
            )
        print(f"deleted {tag(key)}")
        return 0
    finally:
        rw.close()


if __name__ == "__main__":
    sys.exit(main())
