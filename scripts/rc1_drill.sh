#!/usr/bin/env bash
# R97-R98 Isolated Upgrade, Rollback & Non-Interference Drill for Docker Manger v1.3.0-rc.1
# Safe to run on Osaka or any Linux ARM64/AMD64 host: uses an isolated container & /tmp data dir,
# never modifies production containers or /opt/docker-manger-osaka-test.
set -euo pipefail

BASE_IMAGE="${BASE_IMAGE:-docker-manger-osaka-rc1:v1.2.1}"
RC_IMAGE="${RC_IMAGE:-docker-manger-osaka-rc1:v1.3.0-rc.1}"
DRILL_NAME="dm-rc1-drill"
DRILL_PORT="${DRILL_PORT:-18099}"
WORK_DIR="/tmp/rc1-drill-$(date +%Y%m%d%H%M%S)"
mkdir -p "$WORK_DIR/data"

cleanup() {
  docker rm -f "$DRILL_NAME" >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "=== [R97/R98] Docker Manger v1.3.0-rc.1 Isolated Drill ==="
echo "Host: $(uname -a)"
echo "Docker: $(docker --version)"
echo "Baseline Image: $BASE_IMAGE"
echo "Candidate Image: $RC_IMAGE"
echo "Workdir: $WORK_DIR"

snapshot_containers() {
  local outfile="$1"
  python3 - "$outfile" "$DRILL_NAME" << 'PY'
import json, subprocess, sys
out_path, skip_name = sys.argv[1], sys.argv[2]
ids = subprocess.check_output(["docker", "ps", "-aq"], text=True).split()
records = {}
if ids:
    raw = json.loads(subprocess.check_output(["docker", "inspect", *ids], text=True))
    for item in raw:
        name = item.get("Name", "").lstrip("/")
        if name == skip_name:
            continue
        mounts = sorted(
            f"{m.get('Source','')}:{m.get('Destination','')}:{m.get('RW','')}"
            for m in (item.get("Mounts") or [])
        )
        records[name] = {
            "id": item.get("Id", ""),
            "started_at": (item.get("State") or {}).get("StartedAt", ""),
            "running": (item.get("State") or {}).get("Running", False),
            "mounts": mounts,
        }
with open(out_path, "w", encoding="utf-8") as f:
    json.dump(records, f, ensure_ascii=False, indent=2, sort_keys=True)
print(f"Snapshotted {len(records)} existing containers -> {out_path}")
PY
}

wait_login_200() {
  local code="000"
  for _ in $(seq 1 20); do
    code="$(curl -sS -m 3 -o /dev/null -w "%{http_code}" "http://127.0.0.1:${DRILL_PORT}/login" 2>/dev/null || echo "000")"
    if [[ "$code" == "200" ]]; then
      echo "  /login -> HTTP $code (OK)"
      return 0
    fi
    sleep 1
  done
  echo "ERROR: /login returned HTTP $code" >&2
  docker logs --tail 40 "$DRILL_NAME" >&2 || true
  exit 1
}

echo "[1/5] Capturing pre-drill snapshot of all existing containers..."
snapshot_containers "$WORK_DIR/before_containers.json"

echo "[2/5] Starting isolated baseline container ($BASE_IMAGE) on 127.0.0.1:${DRILL_PORT}..."
echo "rc1-sentinel-ok" > "$WORK_DIR/data/drill-sentinel.txt"
docker rm -f "$DRILL_NAME" >/dev/null 2>&1 || true
docker run -d --name "$DRILL_NAME" \
  -p "127.0.0.1:${DRILL_PORT}:8090" \
  -v "$WORK_DIR/data:/data" \
  -e ADMIN_PASSWORD="drill-only-password" \
  -e SESSION_SECRET="drill-only-session-secret-0123456789" \
  "$BASE_IMAGE" >/dev/null
wait_login_200

echo "[3/5] Upgrading isolated container to $RC_IMAGE..."
docker rm -f "$DRILL_NAME" >/dev/null
docker run -d --name "$DRILL_NAME" \
  -p "127.0.0.1:${DRILL_PORT}:8090" \
  -v "$WORK_DIR/data:/data" \
  -e ADMIN_PASSWORD="drill-only-password" \
  -e SESSION_SECRET="drill-only-session-secret-0123456789" \
  "$RC_IMAGE" >/dev/null
wait_login_200
grep -qx "rc1-sentinel-ok" "$WORK_DIR/data/drill-sentinel.txt"
echo "  Data volume sentinel intact after upgrade (OK)"

echo "[4/5] Rolling back isolated container to $BASE_IMAGE..."
docker rm -f "$DRILL_NAME" >/dev/null
docker run -d --name "$DRILL_NAME" \
  -p "127.0.0.1:${DRILL_PORT}:8090" \
  -v "$WORK_DIR/data:/data" \
  -e ADMIN_PASSWORD="drill-only-password" \
  -e SESSION_SECRET="drill-only-session-secret-0123456789" \
  "$BASE_IMAGE" >/dev/null
wait_login_200
grep -qx "rc1-sentinel-ok" "$WORK_DIR/data/drill-sentinel.txt"
echo "  Data volume sentinel intact after rollback (OK)"

docker rm -f "$DRILL_NAME" >/dev/null

echo "[5/5] Verifying zero changes to all other containers (ID, StartedAt, Mounts)..."
snapshot_containers "$WORK_DIR/after_containers.json"
python3 - "$WORK_DIR/before_containers.json" "$WORK_DIR/after_containers.json" << 'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as f:
    before = json.load(f)
with open(sys.argv[2], encoding="utf-8") as f:
    after = json.load(f)
diffs = []
for name in sorted(set(before) | set(after)):
    if before.get(name) != after.get(name):
        diffs.append((name, before.get(name), after.get(name)))
if diffs:
    print("FAIL: Existing containers changed during drill!", file=sys.stderr)
    for name, b, a in diffs:
        print(f"  - {name}: before={b} after={a}", file=sys.stderr)
    sys.exit(1)
print(f"PASS: All {len(after)} existing containers kept identical ID, StartedAt, and Mounts.")
PY

cat > "$WORK_DIR/evidence.txt" << EOF
Docker Manger v1.3.0-rc.1 Drill Evidence
Timestamp: $(date -Is)
Host: $(uname -a)
Docker: $(docker --version)
Baseline Image: $BASE_IMAGE
Candidate Image: $RC_IMAGE
Candidate Image ID: $(docker image inspect --format '{{.Id}}' "$RC_IMAGE")
Result: PASS (install -> upgrade -> rollback -> zero interference verified)
EOF

echo "=== DRILL PASSED === Evidence saved to: $WORK_DIR/evidence.txt"
cat "$WORK_DIR/evidence.txt"
