#!/usr/bin/env bash
# Experiment 01: prefix caching on vs off, at concurrency 1, 4, 16.
# Usage: bench/exp01-prefix-cache.sh   (from repo root; restarts the vLLM container twice)
set -euo pipefail
export DOCKER_CONTEXT=${DOCKER_CONTEXT:-default} # native engine (GPU), not Docker Desktop
cd "$(dirname "$0")/.."

OUT=bench/raw/exp01
mkdir -p "$OUT"
# sessions per concurrency level: enough requests for a stable p95 without running for hours
declare -A SESSIONS=([1]=8 [4]=16 [16]=32)

run_mode() { # $1 = on|off
  if [[ $1 == on ]]; then make up >/dev/null; else make up-nocache >/dev/null; fi
  # no grep -m1: it exits early, docker logs gets SIGPIPE, and pipefail aborts the script
  docker logs agentdesk-vllm 2>&1 | grep -E 'GPU KV cache size|enable_prefix_caching=' | tail -2 > "$OUT/$1-server.txt"
  grep -o 'enable_prefix_caching=[A-Za-z]*' "$OUT/$1-server.txt" # proves which mode the server is in
  (cd loadgen && go build -o loadgen .)
  ./loadgen/loadgen -concurrency 1 -sessions 1 -seed 999 >/dev/null 2>&1 || true # warm-up: CUDA graphs, cold cache
  for c in 1 4 16; do
    echo "== prefix cache $1, concurrency $c, sessions ${SESSIONS[$c]} =="
    ./loadgen/loadgen -concurrency "$c" -sessions "${SESSIONS[$c]}" -seed 1 \
      -out "$OUT/$1-c$c.jsonl" 2>"$OUT/$1-c$c.log" | tee "$OUT/$1-c$c.txt" || echo "(run reported failures, see $OUT/$1-c$c.log)"
  done
}

run_mode off
run_mode on   # leave the server in its normal configuration
echo "done: $OUT"
