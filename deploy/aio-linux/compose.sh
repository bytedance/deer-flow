#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
: "${DEER_FLOW_HOME:?Absolute host runtime data directory required}"
: "${DEER_FLOW_CONFIG_PATH:?Absolute production config path required}"
: "${DEER_FLOW_EXTENSIONS_CONFIG_PATH:?Absolute production extension config path required}"
for path in "$DEER_FLOW_HOME" "$DEER_FLOW_CONFIG_PATH" "$DEER_FLOW_EXTENSIONS_CONFIG_PATH"; do
  [[ "$path" == /* && -e "$path" ]] || { echo "Missing absolute path: $path" >&2; exit 1; }
done
export GATEWAY_WORKERS=1
exec docker compose -f docker/docker-compose.yaml -f docker/docker-compose.dood.yaml -f deploy/aio-linux/compose.yaml "$@"
