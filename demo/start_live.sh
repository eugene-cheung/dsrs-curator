#!/usr/bin/env bash
# Start everything the live trace demo needs, then open http://127.0.0.1:8766.
#   Ollama (if not already running) → guided-JSON adapter on :11435 → trace UI on :8766
# Ctrl-C stops what this script started.
set -euo pipefail
cd "$(dirname "$0")/.."

PY=.venv/bin/python
MODEL=$(grep -E '^LLM_MODEL=' .env.demo | cut -d= -f2)
pids=()
# ${pids[@]+...}: macOS bash 3.2 treats an empty array as unbound under set -u.
cleanup() { for p in ${pids[@]+"${pids[@]}"}; do kill "$p" 2>/dev/null || true; done; }
trap cleanup EXIT INT TERM

if ! curl -s -m 2 http://127.0.0.1:11434/api/version >/dev/null; then
  echo "starting ollama serve"
  ollama serve >/tmp/ollama-demo.log 2>&1 & pids+=($!)
  for _ in $(seq 30); do curl -s -m 1 http://127.0.0.1:11434/api/version >/dev/null && break; sleep 1; done
fi
# Capture first: grep -q exits early, and under pipefail that fails the pipeline.
models=$(ollama list)
grep -q "^${MODEL}[[:space:]]" <<<"$models" || { echo "model ${MODEL} is not pulled: ollama pull ${MODEL}"; exit 1; }

if ! curl -s -m 1 -o /dev/null http://127.0.0.1:11435/ 2>/dev/null; then
  "$PY" -m demo.ollama_adapter & pids+=($!)
fi

# Load the model once so the first question in the demo is not a cold start.
curl -s http://127.0.0.1:11434/api/generate -d "{\"model\":\"${MODEL}\",\"keep_alive\":\"30m\"}" >/dev/null || true

"$PY" -m demo.trace_ui --env .env.demo --port 8766 & pids+=($!)
sleep 1
[ -n "${NO_OPEN:-}" ] || open http://127.0.0.1:8766 2>/dev/null || true
wait
