#!/usr/bin/env bash
# Experiment 04: same agent (default phase-3 harness), two customer simulators.
# Usage: bench/exp04-customer.sh   (needs `make up` and `make db-up`)
set -euo pipefail
export DOCKER_CONTEXT=${DOCKER_CONTEXT:-default} # native engine (GPU), not Docker Desktop
cd "$(dirname "$0")/../harness"
OUT=../bench/raw/exp04
mkdir -p "$OUT"
for c in scripted llm; do
  echo "== customer=$c =="
  uv run agentdesk-eval --customer "$c" --trials 5 --concurrency 4 --out "$OUT/$c.jsonl" | tail -10 | tee "$OUT/$c.txt"
done
echo "done: $OUT"
