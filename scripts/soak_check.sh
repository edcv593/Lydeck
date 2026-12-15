#!/usr/bin/env bash
# R97 72-Hour Stability Observation Snapshot Script (read-only)
set -euo pipefail

CONTAINER="${CONTAINER:-docker-manger-osaka-test-center-1}"
LOGIN_URL="${LOGIN_URL:-http://127.0.0.1:18090/login}"
LOG_FILE="${LOG_FILE:-/tmp/dm-soak-72h.log}"

TS="$(date -Is)"
HTTP_CODE="$(curl -fsS -m 5 -o /dev/null -w "%{http_code}" "$LOGIN_URL" || echo "000")"
STATS="$(docker stats --no-stream --format '{{.CPUPerc}} | {{.MemUsage}} ({{.MemPerc}})' "$CONTAINER" 2>/dev/null || echo 'N/A')"
RESTARTS="$(docker inspect --format '{{.RestartCount}} | started={{.State.StartedAt}} | status={{.State.Status}}' "$CONTAINER" 2>/dev/null || echo 'N/A')"
ERR_COUNT="$(docker logs --since 1h "$CONTAINER" 2>&1 | grep -ciE 'Traceback|ERROR in app' || true)"

LINE="[$TS] http=$HTTP_CODE | $STATS | restarts=$RESTARTS | err_1h=$ERR_COUNT"
echo "$LINE" | tee -a "$LOG_FILE"
