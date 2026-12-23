#!/usr/bin/env bash
# Scaling benchmark on the machine that hosts the registry, against a second,
# empty DHIS2 instance (compose project "t2dbench", 127.0.0.1:8081 only).
# It never writes to the registry's containers, volumes or database.
#
#   ./run_on_server.sh preflight                     read-only: what this machine has
#   ./run_on_server.sh up <dhis2-image> <db-image>   start the empty test instance
#   ./run_on_server.sh run <label> [levels]          import the program, load, query, analytics
#   ./run_on_server.sh down                          remove the test instance and its volumes
#   ./run_on_server.sh registry-log <container>      read-only: the registry's log of the failed analytics run
#
# BENCH_MIN_FREE_GIB (default 20): loading stops and analytics is skipped below
# this much free disk; the test server is stopped if analytics eats into half of it.
# BENCH_MIN_MEM_GIB (default 10): memory that must be available before "up".
# BENCH_ANALYTICS_LEVELS (default: every level): levels after which analytics tables are generated.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPTS="$(dirname "$HERE")"; REPO="$(dirname "$SCRIPTS")"
PORT="${BENCH_PORT:-8081}"; URL="http://127.0.0.1:$PORT"
MIN_FREE_GIB="${BENCH_MIN_FREE_GIB:-20}"; MIN_MEM_GIB="${BENCH_MIN_MEM_GIB:-10}"
PROJECT=t2dbench

compose() { docker compose -p "$PROJECT" -f "$HERE/docker-compose.yml" ${BENCH_COMPOSE_EXTRA:+-f "$BENCH_COMPOSE_EXTRA"} "$@"; }
die() { echo "STOP: $*" >&2; exit 1; }
docker_root() { docker info -f '{{.DockerRootDir}}'; }
free_gib() { df -BG --output=avail "$1" | tail -1 | tr -dc 0-9; }
mem_gib() { awk '/MemAvailable/ {printf "%d", $2/1048576}' /proc/meminfo; }
port_busy() { ss -ltn 2>/dev/null | awk '{print $4}' | grep -q ":$PORT\$"; }

preflight() {
  set +e                                  # report everything, even when one command is missing
  echo "== machine"; echo "cpus: $(nproc)"; free -g | sed -n 1,2p
  echo "memory available: $(mem_gib) GiB   swap: $(awk '/SwapTotal/ {printf "%d", $2/1048576}' /proc/meminfo) GiB"
  echo "== disk"; df -h / "$(docker_root)" | awk '!seen[$0]++'
  echo "== docker"; docker --version; docker compose version; docker system df
  echo "== running containers"; docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}'
  echo "== their images (give these exact names to 'up' for the same-build run)"
  for c in $(docker ps -q); do
    docker inspect -f '{{.Name}}  image={{.Config.Image}}  id={{.Image}}  project={{index .Config.Labels "com.docker.compose.project"}}' "$c"
  done
  echo "== DHIS2 settings of running containers (connection and secret lines left out)"
  for c in $(docker ps -q); do
    if docker exec "$c" test -f /opt/dhis2/dhis.conf 2>/dev/null; then
      echo "-- $(docker inspect -f '{{.Name}}' "$c")"
      docker exec "$c" grep -v -i -E 'connection\.|password|secret|key|token|^[[:space:]]*#|^[[:space:]]*$' /opt/dhis2/dhis.conf \
        || echo "(nothing besides connection settings)"
      docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$c" | grep -E '^(JAVA_OPTS|CATALINA_OPTS|JAVA_TOOL_OPTIONS)=' \
        || echo "(no Java options set)"
    fi
  done
  echo "== port $PORT"; if port_busy; then echo "IN USE: set BENCH_PORT to a free port"; else echo "free"; fi
  echo "== python"; python3 --version; python3 -c 'import venv, ensurepip; print("venv available")' 2>/dev/null \
    || echo "python3-venv is missing: install it, or create $HERE/.venv with requests and psutil by other means"
  echo "== verdict"
  echo "free disk under $(docker_root): $(free_gib "$(docker_root)") GiB (floor for a run: $MIN_FREE_GIB GiB, more is needed for analytics at full volume)"
  echo "memory available now: $(mem_gib) GiB (needed before 'up': $MIN_MEM_GIB GiB)"
}

up() {
  local web="${1:?usage: up <dhis2-image> <db-image>}" db="${2:?usage: up <dhis2-image> <db-image>}"
  docker image inspect "$web" >/dev/null 2>&1 || die "image $web is not on this machine. Pull it first (docker pull $web), or copy the name from 'preflight'."
  docker image inspect "$db" >/dev/null 2>&1 || die "image $db is not on this machine."
  [ -z "$(compose ps -aq 2>/dev/null)" ] || die "the test instance already exists. Run '$0 down' first."
  port_busy && die "port $PORT is in use. Set BENCH_PORT to a free port."
  [ "$(mem_gib)" -ge "$MIN_MEM_GIB" ] || die "only $(mem_gib) GiB of memory is available. Stop the registry's two containers for the run (docker stop <name>, never 'down'), or set BENCH_MIN_MEM_GIB lower to run beside them."
  [ "$(free_gib "$(docker_root)")" -ge "$MIN_FREE_GIB" ] || die "only $(free_gib "$(docker_root)") GiB free under $(docker_root)."
  BENCH_DHIS2_IMAGE="$web" BENCH_DB_IMAGE="$db" BENCH_PORT="$PORT" compose up -d
  echo "waiting for DHIS2 to answer on $URL (a new database takes some minutes) ..."
  for _ in $(seq 1 240); do
    if [ "$(curl -s -o /dev/null -w '%{http_code}' -u admin:district "$URL/api/system/info" || true)" = 200 ]; then
      echo "ready: $(curl -s -u admin:district "$URL/api/system/info" | tr ',' '\n' | grep -E '"(version|revision|buildTime)"' | tr '\n' ' ')"
      return 0
    fi
    sleep 10
  done
  die "DHIS2 did not answer within 40 minutes. See: docker compose -p $PROJECT logs web | tail -50"
}

run() {
  local label="${1:?usage: run <label> [levels]}" levels="${2:-100,500,1000,2280}"
  local out="$SCRIPTS/results/scaling_benchmark_${label}.json" py="$HERE/.venv/bin/python" rc=0
  [ ! -e "$out" ] || die "$out exists. Choose another label or move the file."
  [ -n "$(compose ps -q web 2>/dev/null)" ] || die "the test instance is not running. Run '$0 up ...' first."
  if [ ! -x "$py" ]; then
    python3 -m venv "$HERE/.venv" && "$py" -m pip install --quiet requests psutil
  fi
  mkdir -p "$HERE/logs" "$SCRIPTS/results"
  BENCH_URL="$URL" BENCH_USER=admin BENCH_PASS=district "$py" -u "$SCRIPTS/scaling_benchmark.py" \
    --confirm-test-instance --local --analytics --import-metadata "$REPO/metadata/diabetes_registry_program.json" \
    --levels "$levels" --analytics-levels "${BENCH_ANALYTICS_LEVELS:-$levels}" \
    --min-free-gib "$MIN_FREE_GIB" --disk-path "$(docker_root)" --out "$out" \
    2>&1 | tee "$HERE/logs/${label}_client.log" || rc=${PIPESTATUS[0]}
  if [ "$rc" = 3 ]; then
    echo "free disk fell too low during analytics: stopping the test server"; compose stop web
  fi
  # What the server itself said, and what the database holds.
  compose logs --no-color --no-log-prefix web > "$HERE/logs/${label}_server.log" 2>&1 || true
  { echo "# lines of the test server's log that mention analytics tables, and errors with their context"
    grep -n -i -E 'analytics.*(table|update|failed|error)|Process failed|(^| )ERROR ' -A12 "$HERE/logs/${label}_server.log" | tail -n 600
  } > "$SCRIPTS/results/scaling_benchmark_${label}_server_messages.txt" || true
  { echo "# database size, then the 25 largest tables with indexes (size, rows estimated by the planner)"
    compose exec -T db psql -U dhis -d dhis -At -F '	' \
      -c "select 'database', pg_size_pretty(pg_database_size(current_database()))" \
      -c "select c.relname, pg_size_pretty(pg_total_relation_size(c.oid)), c.reltuples::bigint from pg_class c join pg_namespace n on n.oid = c.relnamespace where n.nspname = 'public' and c.relkind = 'r' order by pg_total_relation_size(c.oid) desc limit 25" \
      -c "select 'analytics tables in all', pg_size_pretty(coalesce(sum(pg_total_relation_size(c.oid)), 0)::bigint) from pg_class c join pg_namespace n on n.oid = c.relnamespace where n.nspname = 'public' and c.relkind = 'r' and c.relname like 'analytics%'"
  } > "$SCRIPTS/results/scaling_benchmark_${label}_database.txt" 2>&1 || true
  echo; echo "finished with exit code $rc. Files to send back:"; ls -1 "$SCRIPTS/results/scaling_benchmark_${label}"*
  return "$rc"
}

down() { compose down -v --remove-orphans; echo "test instance and its volumes removed"; }

# Read-only: what the registry's own DHIS2 container logged on the day analytics failed.
registry_log() {
  local c="${1:?usage: registry-log <registry-dhis2-container> [day, default 2026-10-30]}" day="${2:-2026-10-30}"
  local out="$SCRIPTS/results/analytics_failure_registry_log_${day}.txt"
  mkdir -p "$SCRIPTS/results"
  { echo "# container log of $c: lines of $day that mention analytics or an error, each with the 30 lines after it"
    docker logs "$c" 2>&1 \
      | awk -v d="$day" '/20[0-9][0-9]-[0-9][0-9]-[0-9][0-9]T/ { on = index($0, d) > 0 } on' \
      | grep -n -i -E 'analytics|ERROR' -A30 | head -n 1500
  } > "$out"
  echo "$(($(wc -l < "$out") - 1)) lines written to $out"
  echo "container started: $(docker inspect -f '{{.Created}}' "$c")  (if later than $day, the container log no longer has that day;"
  echo "then look in the container: docker exec $c ls -la /opt/dhis2/logs)"
}

case "${1:-}" in
  preflight) preflight ;;
  up) shift; up "$@" ;;
  run) shift; run "$@" ;;
  down) down ;;
  registry-log) shift; registry_log "$@" ;;
  *) sed -n 2,15p "$0"; exit 1 ;;
esac
