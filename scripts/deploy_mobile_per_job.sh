#!/usr/bin/env bash
# Run from a verified git archive extracted in /opt/pocket48-mobile/releases/<sha>.
set -Eeuo pipefail
trap 'echo "Preflight failed at line $LINENO" >&2' ERR
[[ $EUID == 0 ]] || { echo 'Run as root'; exit 1; }
exec 9>/run/lock/pocket48-mobile-release.lock
flock -n 9
cd "$(dirname "$0")/.."
R=$PWD
sha=${R##*/}
[[ $sha =~ ^[a-f0-9]{40}$ && $R == "/opt/pocket48-mobile/releases/$sha" ]]
envfile=/etc/pocket48-mobile/app.env
api=pocket48-mobile-api.service
worker=pocket48-mobile-worker.service
units=("$api" "$worker")
drop=zzz-mobile-per-job.conf
db=/var/lib/pocket48-mobile/mobile.sqlite3
[[ -f $envfile && ! -L $envfile && -f $db ]]
exec_path() {
  systemctl show "$1" -p ExecStart --value | sed -n 's/.*path=\([^ ;]*\).*/\1/p'
}
old=$(exec_path "$api")
old=${old%/.venv/bin/*}
[[ $old =~ ^/opt/pocket48-mobile/releases/[0-9a-f]{40}$ && $old != "$R" ]]
echo "Current: $old  Target: $R"
for unit in "${units[@]}"; do
  systemctl is-active --quiet "$unit"
  [[ $(exec_path "$unit") == "$old"/.venv/bin/* ]]
  [[ ! -e /etc/systemd/system/$unit.d/$drop ]]
done
diff -qr --exclude=__pycache__ "$old/src/pocket48_summarizer/migrations" "$R/src/pocket48_summarizer/migrations"
umask 022
chown root:pocket48 "$R"
chmod 0750 "$R"
"$old/.venv/bin/python" -m venv "$R/.venv"
py=$R/.venv/bin/python
"$py" -m pip install -q -r requirements.lock
"$py" -m pip install -q --no-deps .
"$py" -m pip check
runuser -u pocket48 -- "$py" -c 'from pocket48_summarizer.mobile.budget import _job_budget_cap'
umask 077
B=$(mktemp -d /root/pocket48-per-job.XXXXXXXX)
echo "Backup: $B"
cp -a "$envfile" "$B/app.env"
printf '%s\n' "$old" > "$B/previous-release"
# Reuse the exact CLI and flags in each systemd service. Do not alter its working directory.
"$py" - "$old" "$R" "$B" "${units[@]}" <<'PY'
import re,sys
from pathlib import Path
from pocket48_summarizer.ops_profile import systemd_show
old,new,backup,*units=sys.argv[1:]
for unit in units:
    args=systemd_show(unit)["exec_argv"]
    if not args or not args[0].startswith(old+"/.venv/bin/") or not all(
        re.fullmatch(r"[a-zA-Z0-9_.,:/=@+-]+", arg) for arg in args
    ):
        raise SystemExit("Inspect unsupported ExecStart for "+unit)
    args=[arg.replace(old+"/",new+"/") for arg in args]
    if not Path(args[0]).is_file():
        raise SystemExit("Missing executable for "+unit)
    Path(backup,unit).write_text("[Service]\nExecStart=\nExecStart="+" ".join(args)+"\n")
PY
verify() {
  local pid
  pid=$(systemctl show "$1" -p MainPID --value)
  [[ $pid =~ ^[1-9][0-9]*$ && $(exec_path "$1") == "$R"/.venv/bin/* ]] || return 1
  "$py" - "$pid" "$sha" "$1" <<'PY'
import json,sys,time
from pathlib import Path
pid,sha,unit=sys.argv[1:]
try:
    env=Path("/proc",pid,"environ").read_bytes().split(b"\0")
    required=["APP_RELEASE="+sha,"MOBILE_SINGLE_JOB_GATE_ENABLED=false",
              "MOBILE_BUDGET_CNY=5","DATA_DIR=/var/lib/pocket48-mobile",
              "DATABASE_NAME=mobile.sqlite3"]
    if not all(x.encode() in env for x in required):
        sys.exit(1)
    if unit.endswith("-worker.service"):
        directory=next((x.split(b"=",1)[1].decode() for x in env
                        if x.startswith(b"MAINTENANCE_DIR=")), "/var/lib/pocket48-mobile")
        beat=json.loads(Path(directory,"mobile-worker-heartbeat").read_text())
        if beat["pid"] != int(pid) or abs(time.time()*1000-beat["updated_ms"])>45000:
            sys.exit(1)
except (OSError,ValueError,KeyError):
    sys.exit(1)
PY
}
check_idle() {
  "$py" - "$db" "$@" <<'PY'
import sqlite3,sys
from pathlib import Path
from pocket48_summarizer.mobile.authorization import _single_job_blockers
p=Path(sys.argv[1]).resolve()
if p.with_name("restore-safety-gate.json").exists():
    raise SystemExit("Restore gate active")
c=sqlite3.connect(p.as_uri()+"?mode=ro",uri=True)
c.row_factory=sqlite3.Row
blocked=_single_job_blockers(c)
if blocked:
    raise SystemExit("Wait for idle: "+str(blocked))
if c.execute("SELECT count(*) FROM mobile_budget WHERE id=1 AND limit_micros=5000000 AND unknown_micros=0 AND guard_state='ok'").fetchone()[0]!=1:
    raise SystemExit("Check budget ledger")
if len(sys.argv)>2:
    d=sqlite3.connect(sys.argv[2])
    c.backup(d)
    if d.execute("PRAGMA quick_check").fetchone()[0]!="ok":
        raise SystemExit("Backup integrity failed")
    d.close()
PY
}
check_idle
restore() {
  trap - EXIT ERR
  set +e
  echo "Switch failed. Restoring service configuration from $B" >&2
  systemctl stop "$api" "$worker"
  cp -a "$B/app.env" "$envfile"
  for unit in "${units[@]}"; do rm -f "/etc/systemd/system/$unit.d/$drop"; done
  systemctl daemon-reload
  systemctl start "$worker" "$api"
  exit 1
}
trap 'systemctl start "$api"' EXIT
systemctl stop "$api"
check_idle
trap restore EXIT
systemctl stop "$worker"
check_idle "$B/mobile.sqlite3"
sed -i -E '/^(APP_RELEASE|MOBILE_SINGLE_JOB_GATE_ENABLED|MOBILE_AUTHORIZATION_POLICY|MOBILE_BUDGET_CNY)=/d' "$envfile"
printf '\nAPP_RELEASE=%s\nMOBILE_SINGLE_JOB_GATE_ENABLED=false\nMOBILE_BUDGET_CNY=5\n' "$sha" >> "$envfile"
for unit in "${units[@]}"; do
  install -D -m 0600 "$B/$unit" "/etc/systemd/system/$unit.d/$drop"
done
systemctl daemon-reload
systemctl start "$worker"
for i in {1..45}; do
  if verify "$worker"; then break; fi
  sleep 1
done
verify "$worker"
systemctl start "$api"
for i in {1..45}; do
  if curl -fs --max-time 3 https://api.snh48stats.top/healthz |
     "$py" -c 'import sys,json; d=json.load(sys.stdin);sys.exit(0 if d.get("release")==sys.argv[1] and d.get("status")=="ok" and d.get("missing_configuration")==[] and d.get("worker_enabled") is False else 1)' "$sha" 2>/dev/null; then
    verify "$api"
    verify "$worker"
    trap - EXIT ERR
    echo "DEPLOY OK $sha | CNY 5/job | backup $B"
    exit 0
  fi
  sleep 2
done
echo "Health check failed" >&2
exit 1
