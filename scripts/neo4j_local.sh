#!/usr/bin/env bash
# Repo-local Neo4j Community 5.26 for development and the `-m neo4j` tests. No Docker.
#
# Runs the tarball unpacked at tools/neo4j/current (fetched by scripts/fetch_tools.sh) with the Java that
# mise.toml pins. Data, logs and temp files stay inside tools/neo4j/current (gitignored).
#
#   scripts/neo4j_local.sh start     configure, set the initial password once, start, wait for bolt
#   scripts/neo4j_local.sh stop      stop it (no-op if it is not running)
#   scripts/neo4j_local.sh status    say whether it is running (exit 0 if running, 3 if not)
#   scripts/neo4j_local.sh restart   stop, then start
#
# Every command is idempotent and can be run from any folder. It listens on 127.0.0.1 only:
# bolt 7687, http 7474. Heap 1G, page cache 512M.
#
# The first `start` generates a random password for the `neo4j` user, writes it to the repo's
# gitignored .env as MEDIGRAPH_NEO4J_PASSWORD (with MEDIGRAPH_NEO4J_URI), and never prints it.
# If .env already has MEDIGRAPH_NEO4J_PASSWORD, that value is used instead, read the way the CLI
# and the tests read it (`export ` prefix and one pair of surrounding quotes allowed).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NEO4J_DIR="$ROOT/tools/neo4j/current"
CONF="$NEO4J_DIR/conf/neo4j.conf"
ENV_FILE="$ROOT/.env"
BOLT_PORT=7687
HTTP_PORT=7474
BEGIN_MARK="# >>> medigraph local settings (scripts/neo4j_local.sh) >>>"
END_MARK="# <<< medigraph local settings <<<"

die() { echo "neo4j_local: $*" >&2; exit 1; }

[ -x "$NEO4J_DIR/bin/neo4j" ] || die "no Neo4j at $NEO4J_DIR; run scripts/fetch_tools.sh first"
cd "$ROOT"  # so mise picks up the repo's mise.toml (Java temurin-21)

mkdir -p "$NEO4J_DIR/tmp"
# Keep the JVMs' temp files (netty native libs, perf data) inside the repo.
export JDK_JAVA_OPTIONS="-Djava.io.tmpdir=$NEO4J_DIR/tmp -XX:-UsePerfData"
export TMPDIR="$NEO4J_DIR/tmp/"
export NEO4J_HOME="$NEO4J_DIR"
export NEO4J_CONF="$NEO4J_DIR/conf"

neo() { mise exec -- "$NEO4J_DIR/bin/neo4j" "$@" 2> >(grep -v '^NOTE: Picked up JDK_JAVA_OPTIONS' >&2); }
admin() { mise exec -- "$NEO4J_DIR/bin/neo4j-admin" "$@" 2> >(grep -v '^NOTE: Picked up JDK_JAVA_OPTIONS' >&2); }

port_open() { (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }

configure() {
  if grep -qF "$BEGIN_MARK" "$CONF"; then
    return 0
  fi
  cat >>"$CONF" <<EOF

$BEGIN_MARK
server.default_listen_address=127.0.0.1
server.bolt.listen_address=127.0.0.1:$BOLT_PORT
server.http.listen_address=127.0.0.1:$HTTP_PORT
server.memory.heap.initial_size=1g
server.memory.heap.max_size=1g
server.memory.pagecache.size=512m
dbms.usage_report.enabled=false
server.jvm.additional=-Djava.io.tmpdir=$NEO4J_DIR/tmp
server.jvm.additional=-XX:-UsePerfData
$END_MARK
EOF
  echo "neo4j_local: configured $CONF (127.0.0.1 only, bolt $BOLT_PORT, http $HTTP_PORT, heap 1g, page cache 512m)"
}

env_value() {  # print the value of KEY from .env, or nothing; parsed like neo4j_io.read_env_file
  # (blank and # lines skipped, an `export ` prefix and one pair of matching quotes removed, the
  # last line for KEY wins), so this script, the CLI, the tests and docker compose read one password.
  [ -f "$ENV_FILE" ] || return 0
  local line key value first last found=""
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line#"${line%%[![:space:]]*}"}"
    line="${line%"${line##*[![:space:]]}"}"
    case "$line" in
      "" | "#"*) continue ;;
      *=*) ;;
      *) continue ;;
    esac
    key="${line%%=*}"
    value="${line#*=}"
    key="${key#export }"
    key="${key#"${key%%[![:space:]]*}"}"
    key="${key%"${key##*[![:space:]]}"}"
    value="${value#"${value%%[![:space:]]*}"}"
    value="${value%"${value##*[![:space:]]}"}"
    if [ "${#value}" -ge 2 ]; then
      first="${value:0:1}"
      last="${value:${#value}-1:1}"
      if [ "$first" = "$last" ] && { [ "$first" = '"' ] || [ "$first" = "'" ]; }; then
        value="${value:1:${#value}-2}"
      fi
    fi
    if [ "$key" = "$1" ]; then
      found="$value"
    fi
  done <"$ENV_FILE"
  printf '%s' "$found"
}

init_password() {
  if [ -e "$NEO4J_DIR/data/dbms/auth.ini" ] || [ -d "$NEO4J_DIR/data/databases/system" ]; then
    [ -n "$(env_value MEDIGRAPH_NEO4J_PASSWORD)" ] ||
      echo "neo4j_local: warning: Neo4j is initialised but .env has no MEDIGRAPH_NEO4J_PASSWORD" >&2
    return 0
  fi
  local pw
  pw="$(env_value MEDIGRAPH_NEO4J_PASSWORD)"
  if [ -z "$pw" ]; then
    pw="$(LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c 32 || true)"
    [ "${#pw}" -eq 32 ] || die "could not generate a password"
    touch "$ENV_FILE"
    chmod 600 "$ENV_FILE"
    {
      [ -n "$(env_value MEDIGRAPH_NEO4J_URI)" ] || echo "MEDIGRAPH_NEO4J_URI=bolt://127.0.0.1:$BOLT_PORT"
      echo "MEDIGRAPH_NEO4J_PASSWORD=$pw"
    } >>"$ENV_FILE"
    echo "neo4j_local: wrote a new random password to .env (MEDIGRAPH_NEO4J_PASSWORD)"
  fi
  admin dbms set-initial-password "$pw" >/dev/null
  echo "neo4j_local: initial password set for user neo4j"
}

is_running() { neo status >/dev/null 2>&1; }

start() {
  configure
  init_password
  if is_running; then
    echo "neo4j_local: already running"
  else
    if port_open "$BOLT_PORT" || port_open "$HTTP_PORT"; then
      die "port $BOLT_PORT or $HTTP_PORT is already taken by another process"
    fi
    neo start >/dev/null
  fi
  local i
  for i in $(seq 1 120); do
    if port_open "$BOLT_PORT"; then
      echo "neo4j_local: running, bolt://127.0.0.1:$BOLT_PORT (logs: tools/neo4j/current/logs)"
      return 0
    fi
    sleep 1
  done
  die "bolt did not open within 120 s; see $NEO4J_DIR/logs/neo4j.log"
}

stop() {
  if is_running; then
    neo stop >/dev/null
    echo "neo4j_local: stopped"
  else
    echo "neo4j_local: not running"
  fi
}

status() {
  if is_running; then
    echo "neo4j_local: running, bolt://127.0.0.1:$BOLT_PORT"
  else
    echo "neo4j_local: not running"
    return 3
  fi
}

case "${1:-}" in
  start) start ;;
  stop) stop ;;
  status) status ;;
  restart) stop; start ;;
  *) echo "usage: scripts/neo4j_local.sh {start|stop|status|restart}" >&2; exit 2 ;;
esac
