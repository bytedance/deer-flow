#!/usr/bin/env bash
#
# wait-for-port.sh - Wait for a TCP port to become available
#
# Usage: ./scripts/wait-for-port.sh <port> [timeout_seconds] [service_name] [child_pid]
#
# Arguments:
#   port             - TCP port to wait for (required)
#   timeout_seconds  - Max seconds to wait (default: 60)
#   service_name     - Display name for messages (default: "Service")
#   child_pid        - Optional PID of the service launcher. If it exits before
#                      the port opens, exit 2 instead of waiting out the timeout
#                      or accepting a listener owned by another process.
#
# Exit codes:
#   0 - Port is listening
#   1 - Timed out waiting
#   2 - The watched launcher exited before the port opened

PORT="${1:?Usage: wait-for-port.sh <port> [timeout] [service_name] [child_pid]}"
TIMEOUT="${2:-60}"
SERVICE="${3:-Service}"
CHILD_PID="${4:-}"

case "$PORT" in
    ''|*[!0-9]*)
        echo "Port must be a numeric TCP port: $PORT" >&2
        exit 1
        ;;
esac

if [ "$PORT" -lt 1 ] || [ "$PORT" -gt 65535 ]; then
    echo "Port must be between 1 and 65535: $PORT" >&2
    exit 1
fi

case "$CHILD_PID" in
    '') ;;
    *[!0-9]*)
        echo "Child PID must be numeric: $CHILD_PID" >&2
        exit 1
        ;;
esac

elapsed=0
interval=1

is_port_listening() {
    if command -v powershell.exe >/dev/null 2>&1; then
        if WAIT_FOR_PORT_PORT="$PORT" powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "\$ErrorActionPreference='SilentlyContinue'; \$Port = [int]\$env:WAIT_FOR_PORT_PORT; if (Get-NetTCPConnection -LocalPort \$Port -State Listen) { exit 0 } else { exit 1 }" >/dev/null 2>&1; then
            return 0
        fi
    fi

    if command -v lsof >/dev/null 2>&1; then
        if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t >/dev/null 2>&1; then
            return 0
        fi
    fi

    if command -v ss >/dev/null 2>&1; then
        if ss -ltn "( sport = :$PORT )" 2>/dev/null | tail -n +2 | grep -q .; then
            return 0
        fi
    fi

    if command -v netstat >/dev/null 2>&1; then
        if netstat -ltn 2>/dev/null | awk '{print $4}' | grep -Eq "(^|[.:])${PORT}$"; then
            return 0
        fi
    fi

    return 1
}

child_gone() {
    [ -n "$CHILD_PID" ] && ! kill -0 "$CHILD_PID" 2>/dev/null
}

while true; do
    # Check liveness before the port probe. A listener left by another process
    # must not make a launcher that already exited look successful; the port
    # probe can also be slow on Windows.
    if child_gone; then
        printf "\r  %-60s\r" ""   # clear the waiting line
        exit 2
    fi
    if is_port_listening; then
        # The probe can take long enough for the launcher to exit after the
        # first check. Do not accept a listener that another process now owns.
        if child_gone; then
            printf "\r  %-60s\r" ""   # clear the waiting line
            exit 2
        fi
        break
    fi
    if [ "$elapsed" -ge "$TIMEOUT" ]; then
        echo ""
        echo "✗ $SERVICE failed to start on port $PORT after ${TIMEOUT}s"
        exit 1
    fi
    printf "\r  Waiting for %s on port %s... %ds" "$SERVICE" "$PORT" "$elapsed"
    sleep "$interval"
    elapsed=$((elapsed + interval))
done

printf "\r  %-60s\r" ""   # clear the waiting line
