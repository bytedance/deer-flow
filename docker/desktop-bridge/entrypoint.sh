#!/bin/bash
# Supervisor of the DeerFlow desktop bridge image.
#
# Starts a virtual X display, the accessibility bus, a window manager, the
# desktop application, MIT cua-driver on loopback and the bridge. Everything
# runs as one unprivileged user and writes only under DESKTOP_STATE_DIR, so
# the container works with a read-only root filesystem and no capabilities.
set -euo pipefail

STATE="${DESKTOP_STATE_DIR:-/tmp/desktop}"
APP_HOME="$STATE/home"
APP_COMMAND="${DESKTOP_APP_COMMAND:-firefox-esr --no-remote about:blank}"
RESET_ON_CLOSE="${DESKTOP_RESET_ON_CLOSE:-true}"
DRIVER_PORT="${DESKTOP_DRIVER_PORT:-7777}"
export DISPLAY="${DISPLAY:-:99}"

bridge_token="${DESKTOP_BRIDGE_TOKEN:-${CUA_ENV_TOKEN:-}}"
if [ "${#bridge_token}" -lt 32 ]; then
  echo "desktop bridge: set DESKTOP_BRIDGE_TOKEN (or CUA_ENV_TOKEN) to a random value of at least 32 characters." >&2
  exit 64
fi

# The desktop services keep their caches in a home of their own, apart from
# the application home that is wiped between conversations.
umask 077
mkdir -p "$STATE/services" "$STATE/run"
export HOME="$STATE/services"
export XDG_RUNTIME_DIR="$STATE/run"
export DESKTOP_STATE_DIR="$STATE"

Xvfb "$DISPLAY" -screen 0 "${DESKTOP_SCREEN:-1280x800x24}" -nolisten tcp &
xvfb_pid=$!
for _ in $(seq 1 100); do
  xdpyinfo >/dev/null 2>&1 && break
  sleep 0.1
done
xdpyinfo >/dev/null 2>&1 || { echo "desktop bridge: Xvfb did not start." >&2; exit 1; }

# Applications publish their accessibility tree on the AT-SPI bus, which
# needs a D-Bus session. Without it the agent only gets screenshots.
eval "$(dbus-launch --sh-syntax)"
export DBUS_SESSION_BUS_ADDRESS
export GNOME_ACCESSIBILITY=1 NO_AT_BRIDGE=0 MOZ_ENABLE_WAYLAND=0
/usr/libexec/at-spi-bus-launcher --launch-immediately &
openbox &

# The application never sees the tokens in its environment. It restarts when
# it exits, so the agent cannot leave the desktop empty, and it starts from an
# empty home after each conversation unless DESKTOP_RESET_ON_CLOSE=false.
(
  while true; do
    if [ "$RESET_ON_CLOSE" = "true" ] || [ ! -d "$APP_HOME" ]; then
      rm -rf "$APP_HOME"
      mkdir -p "$APP_HOME"
    fi
    env -u DESKTOP_BRIDGE_TOKEN -u CUA_ENV_TOKEN HOME="$APP_HOME" setsid bash -c "$APP_COMMAND" &
    echo "$!" >"$STATE/app.pid"
    wait "$!" || true
    sleep 1
  done
) &

# A fresh random token per start keeps the driver's full tool surface behind
# the bridge even for other processes that can reach loopback.
driver_token="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"

env -u DESKTOP_BRIDGE_TOKEN -u CUA_ENV_TOKEN \
  CUA_DRIVER_RS_MCP_HTTP_PORT="$DRIVER_PORT" CUA_DRIVER_RS_MCP_HTTP_TOKEN="$driver_token" \
  CUA_DRIVER_RS_TELEMETRY_ENABLED=false CUA_TELEMETRY_ENABLED=false CUA_DRIVER_RS_UPDATE_CHECK=false \
  cua-driver serve &
driver_pid=$!

reset_command=""
if [ "$RESET_ON_CLOSE" = "true" ]; then
  reset_command="/usr/local/bin/desktop-reset"
fi
DESKTOP_DRIVER_TOKEN="$driver_token" DESKTOP_DRIVER_PORT="$DRIVER_PORT" \
  DESKTOP_BRIDGE_RESET_COMMAND="${DESKTOP_BRIDGE_RESET_COMMAND-$reset_command}" \
  python3 /opt/desktop-bridge/bridge.py &
bridge_pid=$!

# The container is only useful with all three; let the orchestrator restart it.
wait -n "$xvfb_pid" "$driver_pid" "$bridge_pid" || true
echo "desktop bridge: a required process exited; stopping." >&2
exit 1
