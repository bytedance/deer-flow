#!/usr/bin/env bash
set -euo pipefail

export CUDA_DEVICE_ORDER=PCI_BUS_ID

RUNTIME_DIR=/srv/models/qwen4-atomic-eval-20261209/llama-src/build-cuda128
PROFILE_FILE=/etc/qwen4/profile.env

export LD_LIBRARY_PATH="${RUNTIME_DIR}:${LD_LIBRARY_PATH:-}"

if [[ -r "$PROFILE_FILE" ]]; then
  # shellcheck disable=SC1090
  source "$PROFILE_FILE"
fi

: "${QWEN4_MODEL_PATH:=/srv/models/qwen4-atomic-eval-20261209/models/Qwen4-35B-A3B-Uncensored-AD-Q5_K_M-00001-of-00002.gguf}"
: "${QWEN4_CUDA_VISIBLE_DEVICES:=2}"
: "${QWEN4_PORT:=8089}"
: "${QWEN4_CTX_SIZE:=98304}"
: "${QWEN4_BATCH_SIZE:=512}"
: "${QWEN4_UBATCH_SIZE:=256}"
: "${QWEN4_CACHE_TYPE_K:=q8_0}"
: "${QWEN4_CACHE_TYPE_V:=q8_0}"
: "${QWEN4_SPEC_N_MAX:=2}"
: "${QWEN4_PARALLEL:=1}"
: "${QWEN4_DRY_MULTIPLIER:=0.8}"
: "${QWEN4_DRY_BASE:=1.75}"
: "${QWEN4_DRY_ALLOWED_LENGTH:=32}"
: "${QWEN4_DRY_PENALTY_LAST_N:=8192}"
: "${QWEN4_REPEAT_PENALTY:=1.03}"
: "${QWEN4_REPEAT_LAST_N:=512}"

MODEL_PATH="${QWEN4_MODEL_PATH}"
if [[ ! -r "$MODEL_PATH" ]]; then
  echo "FATAL: model ${MODEL_PATH} is missing or unreadable" >&2
  exit 4
fi

cap_int() {
  local name="$1"
  local max="$2"
  local value="${!name}"

  [[ "$value" =~ ^[0-9]+$ ]] || {
    echo "invalid ${name}: ${value}" >&2
    exit 2
  }

  if (( value > max )); then
    echo "capping ${name} from ${value} to ${max}" >&2
    printf -v "$name" '%s' "$max"
  fi
}

cap_int QWEN4_CTX_SIZE 98304
cap_int QWEN4_BATCH_SIZE 512
cap_int QWEN4_UBATCH_SIZE 256

export CUDA_VISIBLE_DEVICES="$QWEN4_CUDA_VISIBLE_DEVICES"

exec "${RUNTIME_DIR}/bin/llama-server" \
  -m "$MODEL_PATH" \
  --alias "local/qwen4-35b-q5" \
  --host 127.0.0.1 \
  --port "$QWEN4_PORT" \
  --jinja \
  --reasoning-format deepseek \
  -lv 4 \
  -ngl 999 \
  -ot "per_layer_token_embd.weight=CPU" \
  --lazy-mode off \
  --fit off \
  -c "$QWEN4_CTX_SIZE" \
  -np "$QWEN4_PARALLEL" \
  -b "$QWEN4_BATCH_SIZE" \
  -ub "$QWEN4_UBATCH_SIZE" \
  --flash-attn on \
  --cache-type-k "$QWEN4_CACHE_TYPE_K" \
  --cache-type-v "$QWEN4_CACHE_TYPE_V" \
  --no-warmup \
  --spec-type draft-mtp \
  --spec-draft-n-max "$QWEN4_SPEC_N_MAX" \
  --split-mode none \
  --dry-multiplier "$QWEN4_DRY_MULTIPLIER" \
  --dry-base "$QWEN4_DRY_BASE" \
  --dry-allowed-length "$QWEN4_DRY_ALLOWED_LENGTH" \
  --dry-penalty-last-n "$QWEN4_DRY_PENALTY_LAST_N" \
  --repeat-penalty "$QWEN4_REPEAT_PENALTY" \
  --repeat-last-n "$QWEN4_REPEAT_LAST_N"
