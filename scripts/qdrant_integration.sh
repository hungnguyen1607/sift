#!/usr/bin/env bash
# End-to-end test of rounds 1-3 together: Common Crawl import, seed packs and
# Qdrant, including Qdrant outages. Prints PASS/FAIL per scenario and a summary;
# exits 1 if anything failed.
#
# Uses ONLY the throwaway `sift_test` database and a temporary Qdrant (the compose
# `qdrant` profile). The real index is never touched. Takes about 10 minutes
# (one scenario deliberately waits out a 3+ minute outage).
#
# Usage, from the repo root with the stack running (SIFT_PORT=8077 docker compose up -d):
#   scripts/qdrant_integration.sh
set -u
cd "$(dirname "$0")/.."

TEST_DB=postgresql://sift:sift@postgres:5432/sift_test
QENV=(-e "SIFT_DATABASE_URL=$TEST_DB" -e SIFT_VECTOR_STORE=qdrant -e SIFT_QDRANT_URL=http://qdrant:6333)
PASS=0
FAIL=0
SUMMARY=()

result() { # name, status (0 = pass), detail
  if [ "$2" = 0 ]; then
    PASS=$((PASS + 1)); SUMMARY+=("PASS  $1  $3"); echo "  -> PASS: $1 ($3)"
  else
    FAIL=$((FAIL + 1)); SUMMARY+=("FAIL  $1  $3"); echo "  -> FAIL: $1 ($3)"
  fi
}
in_api() { docker compose exec -T "${QENV[@]}" api "$@" 2>&1 | grep -v -i "warn"; }
it() { docker compose exec -T api python /tmp/qdrant_it.py "$@" 2>&1 | grep -v -i "warn"; }
sql() { docker compose exec -T postgres psql -U sift -d sift_test -tAc "$1"; }
check() { local out; out=$(it check "$1"); echo "  $out"; echo "$out" | grep -q '^\[OK \]'; }
num() { echo "$1" | sed -n "s/.*$2=\([0-9]*\).*/\1/p"; }
qdrant_up() {
  docker compose --profile qdrant up -d qdrant >/dev/null 2>&1
  for _ in $(seq 1 40); do curl -sf -m 2 localhost:6333/readyz >/dev/null && return 0; sleep 1; done
  return 1
}
qdrant_stop() { docker compose --profile qdrant stop qdrant >/dev/null 2>&1; }
drain() { # wait until no queued/running jobs, at most $1 seconds
  local waited=0
  while [ "$waited" -lt "${1:-600}" ]; do
    [ "$(sql "SELECT count(*) FROM jobs WHERE status IN ('queued','running')")" = "0" ] && return 0
    sleep 5; waited=$((waited + 5))
  done
  return 1
}

echo "== setup"
docker compose ps --status running --services | grep -qx api \
  || { echo "start the stack first: SIFT_PORT=8077 docker compose up -d"; exit 2; }
qdrant_up || { echo "qdrant did not become ready"; exit 2; }
curl -s -X DELETE localhost:6333/collections/passages >/dev/null
sql "TRUNCATE pages, passages, jobs, seed_packs RESTART IDENTITY CASCADE" >/dev/null
docker compose cp scripts/qdrant_it.py api:/tmp/qdrant_it.py >/dev/null 2>&1
docker compose exec -T -d "${QENV[@]}" -e SIFT_WORKER_EMBED_THREADS=4 api \
  sh -c 'python -m sift.worker > /tmp/it_worker.log 2>&1'
sleep 8
echo "  test worker started (log: /tmp/it_worker.log in the api container)"

echo "== 1. Common Crawl import -> worker -> Postgres + Qdrant"
in_api sift crawl --commoncrawl "react.dev/*" "docs.python.org/3/*" --max-pages 25 | grep -E "^queued"
drain 600; check "1a import"; result "1a import lands in both stores" $? ""
in_api sift crawl --commoncrawl "react.dev/*" --max-pages 25 | grep -E "^queued"
drain 600; check "1b same import again"; result "1b re-import changes nothing" $? ""

echo "== 2. Seed pack (overlapping the worker's pages) loaded with Qdrant on"
docker compose exec -T api sh -c 'printf "react.dev/*  react-pack\nwww.postgresql.org/docs/current/*  postgres\n" > /tmp/it_p.txt && rm -rf /tmp/it_pack && python -m sift.seeds build commoncrawl --patterns /tmp/it_p.txt --out /tmp/it_pack --per-pattern 20 --workers 4' 2>&1 | grep -E "^built|Error"
in_api sift seed load commoncrawl-devdocs /tmp/it_pack | tail -1
check "2a pack load"; result "2a pack load replaces overlaps cleanly" $? ""
in_api sift seed load commoncrawl-devdocs /tmp/it_pack | tail -1
check "2b same pack again"; result "2b pack reload is idempotent" $? ""

echo "== 3. Deletions"
it evict 40
check "3a eviction"; result "3a eviction removes vectors too" $? ""
it dead-page
in_api sift index refresh --older-than-days 30 --prune | tail -1
check "3b refresh --prune"; result "3b prune removes vectors too" $? ""

echo "== 4. Qdrant outage"
qdrant_stop
in_api sift crawl --commoncrawl "kubernetes.io/docs/*" --max-pages 5 | grep -E "^queued"
sleep 20
n=$(sql "SELECT count(*) FROM pages WHERE source = 'kubernetes.io'")
[ "$n" = "0" ]; result "4a import during outage writes nothing half-way" $? "kubernetes pages in Postgres: $n"

out=$(it search-down); echo "  $out"
r=$(num "$out" results); k=$(num "$out" keyword_only)
[ "${r:-0}" -gt 0 ] && [ "$r" = "$k" ]
result "4b local search falls back to keywords" $? "results=${r:-?} keyword_only=${k:-?}"

code=$(docker compose exec -T "${QENV[@]}" api sh -c 'timeout 15 python -m sift.worker > /tmp/it_w2.log 2>&1; echo $?' | tail -1)
[ "$code" = "124" ]; result "4c worker starts while Qdrant is down" $? "exit=$code (124 = still running after 15 s)"

docker compose exec -T -d "${QENV[@]}" api sh -c 'uvicorn sift.api.main:app --host 127.0.0.1 --port 8099 > /tmp/it_api.log 2>&1'
sleep 15
out=$(it api-probe 8099); echo "  $out"
echo "$out" | grep -q '"health": 200'; result "4d API starts while Qdrant is down" $? "$(echo "$out" | cut -c1-120)"
echo "$out" | grep -q '"vector_store": "unreachable"'; result "4d' health reports the outage" $? ""

out=$(it evict 30); echo "  $out"
b=$(num "$out" before); a=$(num "$out" after)
[ -n "$b" ] && [ "$b" = "$a" ]; result "4f eviction during outage changes nothing" $? "pages before=$b after=$a"

echo "   waiting 200 s with Qdrant down (longer than the old 2.5-minute retry window)..."
sleep 200
qdrant_up
drain 900
failed=$(sql "SELECT count(*) FROM jobs WHERE status = 'failed'")
k=$(sql "SELECT count(*) FROM pages WHERE source = 'kubernetes.io'")
[ "$failed" = "0" ] && [ "${k:-0}" -gt 0 ]
result "4e no job lost after a 3+ minute outage" $? "failed jobs=$failed kubernetes pages=$k"
check "4 after outage"; result "4 stores consistent after the outage" $? ""

echo "== 5. Stale vector + migrate-vectors"
vec=$(python3 -c 'print(",".join(["0.05"] * 384))')
curl -s -X PUT "localhost:6333/collections/passages/points?wait=true" -H 'content-type: application/json' \
  -d "{\"points\":[{\"id\":999999,\"vector\":[$vec],\"payload\":{\"page_id\":999999}}]}" >/dev/null
in_api sift index migrate-vectors --to qdrant | tail -2
check "5 migrate with stale vector"; result "5 migrate-vectors removes stale vectors" $? ""

echo "== 6. API on Qdrant over HTTP"
out=$(it api-probe 8099)
if ! echo "$out" | grep -q '"health": 200'; then
  docker compose exec -T -d "${QENV[@]}" api sh -c 'uvicorn sift.api.main:app --host 127.0.0.1 --port 8098 > /tmp/it_api2.log 2>&1'
  sleep 15
  out=$(it api-probe 8098)
fi
echo "  $out"
echo "$out" | grep -q '"search": 200' && echo "$out" | grep -q '"similar": 200' \
  && ! echo "$out" | grep -q '"search_results": 0'
result "6a index-only search and find_similar work on Qdrant" $? ""
echo "$out" | grep -q '"vector_store": "ok"'; result "6b health reports Qdrant ok (after recovery)" $? ""

echo "== cleanup"
docker compose restart api >/dev/null 2>&1 # stops the temporary worker and APIs
docker compose --profile qdrant rm -sf qdrant >/dev/null 2>&1
docker volume rm sift_qdrantdata >/dev/null 2>&1
echo "  removed the temporary Qdrant; restarted api"

echo
echo "== summary: $PASS passed, $FAIL failed"
printf '%s\n' "${SUMMARY[@]}"
[ "$FAIL" = 0 ]
