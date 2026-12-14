#!/usr/bin/env bash
# scripts/kaggle_vllm.sh
# End-to-end vLLM serving and evaluation script for Kaggle GPU instances (T4 / P100).
# Serves Qwen2.5-7B-Instruct-AWQ with native Hermes tool calling over an OpenAI-compatible API.

set -euo pipefail

MODEL_ID="${DEVCONTEXT_VLLM_MODEL:-Qwen/Qwen2.5-7B-Instruct-AWQ}"
HOST="0.0.0.0"
PORT="8000"
BASE_URL="http://127.0.0.1:${PORT}/v1"
API_KEY="dummy"
SERVER_LOG="vllm_server.log"
GPU_COUNT=$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | wc -l | tr -d ' ' || echo 1)
if [ -z "$GPU_COUNT" ] || [ "$GPU_COUNT" -lt 1 ]; then
    GPU_COUNT=1
fi
TP_SIZE="${DEVCONTEXT_TP_SIZE:-$GPU_COUNT}"
MAX_MODEL_LEN="${DEVCONTEXT_MAX_MODEL_LEN:-16384}"
GPU_UTIL="${DEVCONTEXT_GPU_UTIL:-0.88}"
TOOL_PARSER="${DEVCONTEXT_TOOL_PARSER:-hermes}"
REASONING_PARSER="${DEVCONTEXT_REASONING_PARSER:-}"
MAX_WAIT="${DEVCONTEXT_MAX_WAIT:-600}"

echo "================================================================================"
echo " DEVCONTEXT KAGGLE vLLM BENCHMARK RUNNER"
echo " Model: ${MODEL_ID} (4-bit AWQ, TP=${TP_SIZE}, max_len=${MAX_MODEL_LEN})"
echo " Endpoint: ${BASE_URL}"
echo "================================================================================"

# -----------------------------------------------------------------------------
# 1. Restore previous cache from attached Kaggle dataset if available
# -----------------------------------------------------------------------------
mkdir -p .llm_cache results

if [ -d "/kaggle/input" ]; then
    echo "[Step 1/7] Checking for attached cache dataset in /kaggle/input..."
    CACHE_SRC=$(find /kaggle/input -type d -name ".llm_cache" 2>/dev/null | head -n 1 || true)
    if [ -n "$CACHE_SRC" ]; then
        echo "  Found attached cache at: $CACHE_SRC"
        cp -rn "$CACHE_SRC"/* .llm_cache/ 2>/dev/null || true
        COUNT=$(find .llm_cache -name "*.json" | wc -l)
        echo "  Restored ${COUNT} cached LLM responses. Timed-out runs will resume instantly."
    else
        echo "  No previous cache dataset attached. Starting with clean cache."
    fi
fi

# -----------------------------------------------------------------------------
# 2. Environment & Dependency Setup
# -----------------------------------------------------------------------------
echo "[Step 2/7] Installing / verifying vLLM and OpenAI SDK..."
python3 -m pip install -q --upgrade pip
python3 -m pip install -q "vllm>=0.6.0" "openai>=1.0.0" "mcp>=2.0.0" "pytest>=8.0"
python3 -m pip install -q -e .

# -----------------------------------------------------------------------------
# 3. Start vLLM OpenAI-Compatible Server
# -----------------------------------------------------------------------------
echo "[Step 3/7] Launching vLLM OpenAI server in background..."
echo "  Flags: --quantization awq --tensor-parallel-size ${TP_SIZE} --enable-auto-tool-choice --tool-call-parser ${TOOL_PARSER} --max-model-len ${MAX_MODEL_LEN}"

# Kill any lingering process on port 8000
fuser -k "${PORT}/tcp" 2>/dev/null || true

EXTRA_ARGS=()
if [ -n "$REASONING_PARSER" ]; then
    EXTRA_ARGS+=(--reasoning-parser "$REASONING_PARSER")
fi
if [ -n "${DEVCONTEXT_EXTRA_VLLM_ARGS:-}" ]; then
    # shellcheck disable=SC2206
    EXTRA_ARGS+=(${DEVCONTEXT_EXTRA_VLLM_ARGS})
fi

vllm serve "$MODEL_ID" \
    --host "$HOST" \
    --port "$PORT" \
    --quantization awq \
    --tensor-parallel-size "$TP_SIZE" \
    --enable-auto-tool-choice \
    --tool-call-parser "$TOOL_PARSER" \
    --max-model-len "$MAX_MODEL_LEN" \
    --gpu-memory-utilization "$GPU_UTIL" \
    --trust-remote-code \
    --dtype float16 \
    "${EXTRA_ARGS[@]}" \
    > "$SERVER_LOG" 2>&1 &
VLLM_PID=$!

echo "  Server started with PID ${VLLM_PID}. Logging to ${SERVER_LOG}."

# -----------------------------------------------------------------------------
# 4. Health Check Polling
# -----------------------------------------------------------------------------
echo "[Step 4/7] Waiting for /health check to respond (timeout ${MAX_WAIT}s)..."
ELAPSED=0
HEALTHY=0

while [ $ELAPSED -lt $MAX_WAIT ]; do
    if ! kill -0 $VLLM_PID 2>/dev/null; then
        echo "ERROR: vLLM process exited unexpectedly. Tail of ${SERVER_LOG}:"
        tail -n 60 "$SERVER_LOG"
        exit 1
    fi

    if curl -s -f "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
        HEALTHY=1
        echo "  vLLM server is healthy and ready! (took ${ELAPSED}s)"
        break
    fi

    sleep 5
    ELAPSED=$((ELAPSED + 5))
    echo "  Waiting for model weights to load... (${ELAPSED}s / ${MAX_WAIT}s)"
done

if [ $HEALTHY -ne 1 ]; then
    echo "ERROR: Timed out waiting for /health. Tail of ${SERVER_LOG}:"
    tail -n 60 "$SERVER_LOG"
    kill $VLLM_PID 2>/dev/null || true
    exit 1
fi

# -----------------------------------------------------------------------------
# 5. Export DevContext Environment & Verify /models
# -----------------------------------------------------------------------------
echo "[Step 5/7] Configuring DevContext environment..."
export DEVCONTEXT_BASE_URL="$BASE_URL"
export DEVCONTEXT_API_KEY="$API_KEY"
export DEVCONTEXT_MODEL="$MODEL_ID"

echo "Querying endpoint models via eval.py --list-models:"
python3 eval.py --list-models

# -----------------------------------------------------------------------------
# 6. Run Benchmark Evaluations (3 runs on test split)
# -----------------------------------------------------------------------------
echo "[Step 6/7] Running strict benchmark (SPLIT=${DEVCONTEXT_SPLIT:-test}, RUNS=${DEVCONTEXT_RUNS:-3})..."

DEVCONTEXT_SPLIT="${DEVCONTEXT_SPLIT:-test}"
DEVCONTEXT_RUNS="${DEVCONTEXT_RUNS:-3}"
DEVCONTEXT_METHODS="${DEVCONTEXT_METHODS:-llm_raw agent agent_verified}"
DEVCONTEXT_FRESH_CACHE="${DEVCONTEXT_FRESH_CACHE:-0}"
SUFFIX=""
if [ "$DEVCONTEXT_SPLIT" != "test" ]; then
    SUFFIX="_${DEVCONTEXT_SPLIT}"
fi

OUT_DIR="results"
if [ -n "${DEVCONTEXT_RESULTS_SUBDIR:-}" ]; then
    OUT_DIR="results/${DEVCONTEXT_RESULTS_SUBDIR}"
fi
mkdir -p "$OUT_DIR"

for METHOD in $DEVCONTEXT_METHODS; do
    echo "================================================================================"
    echo " Running Method: ${METHOD} (split=${DEVCONTEXT_SPLIT}, runs=${DEVCONTEXT_RUNS})"
    echo "================================================================================"
    if [ "$DEVCONTEXT_FRESH_CACHE" = "1" ]; then
        rm -rf "/tmp/devcontext_cache_${METHOD}"
        export DEVCONTEXT_CACHE="/tmp/devcontext_cache_${METHOD}"
    fi
    python3 eval.py \
        --method "$METHOD" \
        --runs "$DEVCONTEXT_RUNS" \
        --split "$DEVCONTEXT_SPLIT" \
        --json "${OUT_DIR}/${METHOD}${SUFFIX}.json"
done

# -----------------------------------------------------------------------------
# 7. Persist Artifacts & Clean Up
# -----------------------------------------------------------------------------
echo "[Step 7/7] Persisting results and cache to /kaggle/working..."
if [ -d "/kaggle/working" ]; then
    mkdir -p /kaggle/working/results /kaggle/working/.llm_cache
    cp -r results/* /kaggle/working/results/ 2>/dev/null || true
    cp -r .llm_cache/* /kaggle/working/.llm_cache/ 2>/dev/null || true
    echo "  Artifacts copied successfully. Downloadable via Kaggle Working Directory."
fi

echo "Gracefully stopping vLLM server (PID ${VLLM_PID})..."
kill "$VLLM_PID" 2>/dev/null || true
wait "$VLLM_PID" 2>/dev/null || true

echo "================================================================================"
echo " BENCHMARK COMPLETE! Results stored in results/"
echo "================================================================================"
