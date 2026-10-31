#!/usr/bin/env bash
# Experiment 03: harness hardening, measured one change at a time (additive ablation).
#   A  prompt v1, no guard, no quote check   (phase-2 behaviour on the new tool interface)
#   B  + prompt v2
#   C  + announce-without-acting guard
#   D  + quote check for "unused"            (full phase-3 harness)
# Usage: bench/exp03-harness.sh   (needs `make up` and `make db-up`)
set -euo pipefail
export DOCKER_CONTEXT=${DOCKER_CONTEXT:-default} # native engine (GPU), not Docker Desktop
cd "$(dirname "$0")/../harness"
OUT=../bench/raw/exp03
mkdir -p "$OUT"
make -C .. db-reset >/dev/null

run() { # $1 name, then env assignments
  local name=$1; shift
  echo "== $name: $* =="
  env "$@" uv run agentdesk-eval --trials 5 --concurrency 4 --out "$OUT/$name.jsonl" | tail -10 | tee "$OUT/$name.txt"
}

run A AGENTDESK_PROMPT=v1 AGENTDESK_ACT_GUARD=0 AGENTDESK_REQUIRE_QUOTES=0
run B AGENTDESK_PROMPT=v2 AGENTDESK_ACT_GUARD=0 AGENTDESK_REQUIRE_QUOTES=0
run C AGENTDESK_PROMPT=v2 AGENTDESK_ACT_GUARD=1 AGENTDESK_REQUIRE_QUOTES=0
run D AGENTDESK_PROMPT=v2 AGENTDESK_ACT_GUARD=1 AGENTDESK_REQUIRE_QUOTES=1
echo "done: $OUT"
