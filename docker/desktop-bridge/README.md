# Desktop bridge

A remote desktop for `computer_use.backend: remote_cua` built only from MIT and
distribution packages: Firefox ESR on a virtual X display, driven through MIT
[`cua-driver`](https://github.com/trycua/cua). `bridge.py` serves the call
surface DeerFlow's `CuaRemoteBackend` speaks (`GET /health`, `POST`/`DELETE
/mcp`) and forwards it to `cua-driver serve` on loopback.

DeerFlow publishes no image of this. Build it yourself:

```bash
docker build -t deer-flow/desktop-bridge docker/desktop-bridge
```

`APT_MIRROR` and `PIP_INDEX_URL` are optional build arguments. Every Python
package, `cua-driver` included, installs against a pinned SHA-256 from
`requirements.txt`; regenerate it from `requirements.in` with the command in
that file's header. The `cua-driver` pin must equal the one in
`deerflow/community/cua/installer.py`, and the test suite checks it.

Usage, limits and the security notes are in
[docs/guide/computer-use.md](../../docs/guide/computer-use.md#desktop-bridge-mit).
`../docker-compose.desktop-bridge.yaml` runs the image next to a Compose
deployment.

## Environment

| Variable | Default | Meaning |
| --- | --- | --- |
| `DESKTOP_BRIDGE_TOKEN`, or `CUA_ENV_TOKEN` | required | Bearer token the Gateway sends, 32 characters or more |
| `DESKTOP_BRIDGE_PORT` | `3211` | Port the bridge listens on |
| `DESKTOP_APP_COMMAND` | `firefox-esr --no-remote about:blank` | Application the desktop runs; it restarts when it exits |
| `DESKTOP_RESET_ON_CLOSE` | `true` | Restart the application from an empty home after each conversation |
| `DESKTOP_SCREEN` | `1280x800x24` | Xvfb screen |
| `DESKTOP_STATE_DIR` | `/tmp/desktop` | The only directory the container writes to |
| `DESKTOP_BRIDGE_TOKEN_TYPE` | `click_then_type` | `passthrough` sends `type_text` by element token to the driver unchanged |
| `DESKTOP_BRIDGE_IDLE_SECONDS` | `4500` | Close a session whose caller vanished without `DELETE /mcp` |

## Tests

```bash
cd backend && python -m pytest tests/test_desktop_bridge.py -q
```
