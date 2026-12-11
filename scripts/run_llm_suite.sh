#!/usr/bin/env bash
# The three M7 test-split runs of a frozen suite (v1 by default, or v2 with --suite v2), in the plan's
# order: NL->Cypher (Neo4j up), then RAG, then long context. Each run resumes where it stopped (--resume) and stops starting new questions after its
# own cap (--max-minutes); questions it never reached score 0 and are counted, and the run is labelled
# partial. If the model server fails mid-run, that run stops with no row for the question it was on
# (exit code 2); run the script again once the server is back and it carries on from there.
#
#   scripts/run_llm_suite.sh                     # all three, in order, suite v1
#   scripts/run_llm_suite.sh rag longctx         # a subset (still in the plan's order)
#   scripts/run_llm_suite.sh --suite v2          # the note questions (suite v2), all three
#   NL2CYPHER_MAX_MIN=30 RAG_MAX_MIN=45 LONGCTX_MAX_MIN=150 scripts/run_llm_suite.sh
#
# Suite v1 runs on the cohort graph (out/cohort.json, from data/cohort). Suite v2 runs on the graph
# built with the injected synthetic notes (out/cohort_notes.json, from data/cohort data/cohort/notes;
# that is the graph loaded into Neo4j, with --wipe, for NL->Cypher), and the baselines render the same
# inputs, so their records include the injected note text.
#
# Writes results/<system>-<suite>/ (config.json, predictions.jsonl, llm_cache.jsonl, metrics.json,
# TABLE1.md, README.md) and logs to tools/logs/llm-<system>.log (v1) or llm-<system>-v2.log (v2). The
# caps default to 30 + 45 + 150 minutes: under the plan's 4 h total, with long context at most 2.5 h
# (D23); the dev smoke runs projected about 45 minutes in all for v1 (0.75 h, docs/runs.md).
#
# Everything stays in the repo: the script re-runs itself under `mise exec` (repo mise.toml: Java,
# UV_CACHE_DIR, OLLAMA_HOST=127.0.0.1:11435), refuses any other Ollama server, never starts one, and
# uses the repo-local Neo4j (scripts/neo4j_local.sh). The model, num_ctx, options and prompts are the
# frozen ones (src/medigraph/prompts/run_config.json and PROMPTS.lock); a run refuses to start if the
# lock does not match. All data is synthetic (Synthea).
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [ -z "${MEDIGRAPH_CACHE:-}" ]; then  # set by the repo's mise.toml
  exec mise exec -- "$0" "$@"
fi
if [ -z "${MEDIGRAPH_CAFFEINATED:-}" ] && command -v caffeinate >/dev/null 2>&1; then
  MEDIGRAPH_CAFFEINATED=1 exec caffeinate -dimsu "$0" "$@"  # keep the Mac awake while the runs go
fi

die() { echo "run_llm_suite: $*" >&2; exit 1; }
log() { echo "run_llm_suite: $(date '+%Y-%m-%d %H:%M:%S') $*"; }

REPO_OLLAMA="127.0.0.1:11435"
[ "${OLLAMA_HOST:-}" = "$REPO_OLLAMA" ] || die "OLLAMA_HOST is '${OLLAMA_HOST:-}', not the repo-local $REPO_OLLAMA"
curl -sf --max-time 5 "http://$REPO_OLLAMA/api/version" >/dev/null \
  || die "the repo-local Ollama on $REPO_OLLAMA does not answer (this script never starts one)"

SUITE=v1
if [ "${1:-}" = "--suite" ]; then
  [ "$#" -ge 2 ] || die "--suite needs v1 or v2"
  SUITE="$2"
  shift 2
fi
case "$SUITE" in
  v1) GRAPH=out/cohort.json; INPUTS=(data/cohort); LOGSUFFIX="" ;;
  v2) GRAPH=out/cohort_notes.json; INPUTS=(data/cohort data/cohort/notes); LOGSUFFIX="-v2" ;;
  *) die "unknown suite '$SUITE' (v1, v2)" ;;
esac

if [ "$#" -gt 0 ]; then
  WANT=" $* "
else
  WANT=" nl2cypher rag longctx "
fi
for s in $WANT; do
  case "$s" in nl2cypher|rag|longctx) ;; *) die "unknown system '$s' (nl2cypher, rag, longctx)";; esac
done

mkdir -p tools/logs results out
uv run medigraph prompts check >/dev/null || die "PROMPTS.lock does not match the prompt files; nothing was run"

log "building the suite $SUITE graph (deterministic) from ${INPUTS[*]} into $GRAPH"
uv run medigraph build "${INPUTS[@]}" -o "$GRAPH" >/dev/null || die "medigraph build failed"

status=0
for system in nl2cypher rag longctx; do  # the plan's order, whatever order the arguments came in
  case "$WANT" in *" $system "*) ;; *) continue;; esac
  case "$system" in
    nl2cypher) cap="${NL2CYPHER_MAX_MIN:-30}" ;;
    rag) cap="${RAG_MAX_MIN:-45}" ;;
    longctx) cap="${LONGCTX_MAX_MIN:-150}" ;;
  esac
  if [ "$system" = nl2cypher ]; then
    scripts/neo4j_local.sh status >/dev/null 2>&1 || scripts/neo4j_local.sh start || die "Neo4j did not start"
    log "loading $GRAPH into the repo-local Neo4j (replacing what it holds)"
    uv run medigraph neo4j load "$GRAPH" --wipe >/dev/null || die "medigraph neo4j load failed"
  fi
  log "starting $system on suite $SUITE (cap $cap min) -> results/$system-$SUITE"
  uv run medigraph eval run --system "$system" --suite "$SUITE" --graph "$GRAPH" --cohort "${INPUTS[@]}" \
    --out "results/$system-$SUITE" --resume --max-minutes "$cap" 2>&1 | tee "tools/logs/llm-$system$LOGSUFFIX.log"
  rc=${PIPESTATUS[0]}
  log "$system finished with exit code $rc"
  [ "$rc" -eq 0 ] || status=1
done

uv run medigraph eval report || true
exit "$status"
