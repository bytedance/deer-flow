#!/usr/bin/env bash
# Pre-pull sandbox container image for DeerFlow

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "=========================================="
echo "  Pre-pulling Sandbox Container Image"
echo "=========================================="
echo ""

# Read sandbox.image from config.yaml (handles BOM, CRLF, quotes and nested
# keys the same way docker.sh init does).
IMAGE=""
CONFIGURED=1
if [ -f "config.yaml" ]; then
    if ! IMAGE="$(bash "$SCRIPT_DIR/sandbox-image.sh" config.yaml)"; then
        echo "✗ Could not resolve sandbox.image from config.yaml; refusing to fall back to the default image." >&2
        exit 1
    fi
fi

if [ -z "$IMAGE" ]; then
    # NOTE: not ":latest". The mirror's `:latest` tag is frozen on an old
    # pre-1.9.3 digest that lacks the /v1/bash/* routes required-secrets
    # skills need (see #3921/#3922) — pulling it here would defeat the whole
    # point of this pre-pull helper. Keep this pinned to a version >= 1.9.3.
    IMAGE="enterprise-public-cn-beijing.cr.volces.com/vefaas-public/all-in-one-sandbox:1.11.0"
    CONFIGURED=0
    echo "Using default image: $IMAGE"
else
    echo "Using configured image: $IMAGE"
fi

echo ""

APPLE_PULL_SUCCEEDED=0
if command -v container >/dev/null 2>&1 && [ "$(uname)" = "Darwin" ]; then
    echo "Detected Apple Container on macOS, pulling image..."
    if container image pull -- "$IMAGE"; then
        APPLE_PULL_SUCCEEDED=1
        echo "✓ Sandbox image pulled successfully using Apple Container"
    else
        echo "⚠ Apple Container pull failed, will try Docker"
    fi
fi

if command -v docker >/dev/null 2>&1; then
    echo "Pulling image using Docker..."
    if docker pull -- "$IMAGE"; then
        echo ""
        echo "✓ Sandbox image pulled successfully"
    else
        echo ""
        echo "⚠ Failed to pull sandbox image (this is OK for local sandbox mode)"
    fi
elif [ "$APPLE_PULL_SUCCEEDED" -eq 0 ]; then
    echo "✗ Neither Docker nor Apple Container is available"
    echo "  Please install Docker: https://docs.docker.com/get-docker/"
    exit 1
fi

if [ "$CONFIGURED" -eq 0 ]; then
    echo ""
    echo "⚠ NOTE: pulling this image does not make the sandbox use it."
    echo "  config.yaml has no uncommented 'sandbox.image', so AioSandboxProvider"
    echo "  falls back to its own built-in default at runtime, which is still"
    echo "  pinned to ':latest' (frozen on an old pre-1.9.3 digest — see #3921)."
    echo "  To actually run on $IMAGE, add it explicitly:"
    echo ""
    echo "    sandbox:"
    echo "      image: $IMAGE"
fi
