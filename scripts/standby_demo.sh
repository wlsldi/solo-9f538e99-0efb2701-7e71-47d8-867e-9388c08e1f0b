#!/usr/bin/env bash
# Guided curl walkthrough of the low-tier STANDBY backup feed drill.
# Every call is exactly what the Swagger UI at /docs sends ("Try it out").
#
# Usage:
#   docker compose up -d --build      # or run origin + uvicorn locally
#   bash scripts/standby_demo.sh
#
# Override endpoints: DRILL_BASE_URL=http://localhost:8000 \
#                     ORIGIN_BASE_URL=http://localhost:8081 bash scripts/standby_demo.sh
set -euo pipefail

BASE="${DRILL_BASE_URL:-http://127.0.0.1:8000}"
CURL="curl -sS --max-time 30"

section() { printf '\n\033[1;36m=== %s ===\033[0m\n' "$*"; }
say() { printf '\n--- %s ---\n' "$*"; }

section "0. health"
$CURL "$BASE/healthz"; echo
echo "Interactive API: $BASE/docs   (console: $BASE/console)"

section "1. reset; schedule a confirmed two-segment standby replacement (first=4)"
$CURL -X POST "$BASE/api/reset" -H 'Content-Type: application/json' -d '{}' >/dev/null
$CURL -X POST "$BASE/api/standby/schedule" -H 'Content-Type: application/json' \
  -d '{"first":4,"fetch_mode":"parallel","note":"demo confirmed cut"}' \
  | python3 -c 'import json,sys;r=json.load(sys.stdin);print(json.dumps({k:r[k] for k in ("ok","status","positions","preparation_duration_ms","origin_fetch_count","fetch_mode")},ensure_ascii=False,indent=2))'

say "a second schedule in the same round is rejected"
$CURL -o /tmp/sb_second.json -w 'HTTP %{http_code}\n' -X POST "$BASE/api/standby/schedule" \
  -H 'Content-Type: application/json' -d '{"first":6}'
python3 -c 'import json;print(json.load(open("/tmp/sb_second.json"))["detail"])'

section "2. advance through the cut: window [4,7) carries both discontinuity markers"
for _ in 1 2 3 4 5 6 7; do
  $CURL -X POST "$BASE/api/low/advance" -H 'Content-Type: application/json' -d '{"count":1}' >/dev/null
done
echo "---- low.m3u8 (standby URIs at seg4/5, EXT-X-DISCONTINUITY on cut-in/cut-back)"
$CURL "$BASE/hls/low.m3u8"
echo "---- master lists the standby variant"
$CURL "$BASE/hls/master.m3u8" | grep -E "STREAM-INF|m3u8"
say "downloads: replaced positions serve standby bytes; seg6 is the original program again"
for i in 4 5 6; do
  $CURL -D - "$BASE/hls/segments/low/seg_0$i.ts" -o /tmp/sb_seg_$i.ts \
    -w "seg_0$i: HTTP %{http_code}, %{size_download} bytes\n" | grep -iE "HTTP|x-drill-source"
done

section "3. slide once more: cut-in marker leaves, remaining segment keeps its ordinal"
$CURL -X POST "$BASE/api/low/advance" -H 'Content-Type: application/json' -d '{"count":1}' >/dev/null
$CURL "$BASE/hls/low.m3u8" | grep -E "MEDIA-SEQUENCE|DISCONTINUITY|segments/"

section "4. read failure -> both positions keep the original program"
$CURL -X POST "$BASE/api/reset" -H 'Content-Type: application/json' -d '{}' >/dev/null
$CURL -X POST "$BASE/api/faults" -H 'Content-Type: application/json' \
  -d '{"rendition":"standby","segment":5,"kind":"error"}' >/dev/null
$CURL -X POST "$BASE/api/standby/schedule" -H 'Content-Type: application/json' \
  -d '{"first":4}' | python3 -c 'import json,sys;r=json.load(sys.stdin);print("ok=",r["ok"],"status=",r["status"]);print("reason=",r["reason"])'
$CURL -X POST "$BASE/api/faults/clear" -H 'Content-Type: application/json' -d '{}' >/dev/null

section "5. missed cut-in: slow origin fetches while the live edge advances past first=2"
$CURL -X POST "$BASE/api/reset" -H 'Content-Type: application/json' -d '{}' >/dev/null
( $CURL -X POST "$BASE/api/standby/schedule" -H 'Content-Type: application/json' \
    -d '{"first":2,"fetch_mode":"serial","delay_seconds":[3,0]}' > /tmp/sb_missed.json & )
sleep 1
for _ in 1 2 3; do
  $CURL -X POST "$BASE/api/low/advance" -H 'Content-Type: application/json' -d '{"count":1}' >/dev/null
done
sleep 3.5
python3 -c 'import json;r=json.load(open("/tmp/sb_missed.json"));print("ok=",r["ok"],"status=",r["status"]);print("reason=",r["reason"]);print("preparation_ms=",r["preparation_duration_ms"],"origin_fetch_count=",r["origin_fetch_count"])'
echo "low playlist has no standby content:"; $CURL "$BASE/hls/low.m3u8" | grep -c standby || true

section "6. reset allows a fresh schedule; final standby state"
$CURL -X POST "$BASE/api/reset" -H 'Content-Type: application/json' -d '{}' >/dev/null
$CURL -X POST "$BASE/api/standby/schedule" -H 'Content-Type: application/json' \
  -d '{"first":3,"fetch_mode":"serial"}' -o /dev/null -w "reschedule after reset: HTTP %{http_code}\n"
$CURL "$BASE/api/standby/state" | python3 -m json.tool
echo
echo "Done. Browse $BASE/docs and try POST /api/standby/schedule yourself."
