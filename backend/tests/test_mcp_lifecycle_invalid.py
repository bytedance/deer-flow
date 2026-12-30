"""Invalid ``mcpLifecycle`` must abort lazy MCP initialization deterministically.

An unverifiable ledger can never be published, so a retry loop that keeps
re-running discovery is both a hang and a resource leak. These tests drive the
real ``get_cached_mcp_tools()`` entry in a subprocess (with a timeout) so a
regression cannot hang the pytest worker.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

_CONFIG = {"mcpServers": {"A": {"enabled": True, "type": "stdio", "command": "npx"}}, "skills": {}}

# Each unverifiable ledger must abort before discovery: the fake discovery counter
# must stay at 0, and a pre-existing durable binding must be retired. The same
# call must then recover once the ledger is fixed, without a restart. One process
# checks all of it because its imports dominate the runtime.
_PROGRAM = textwrap.dedent(
    """
    import json
    import os
    from pathlib import Path

    import deerflow.mcp.tools as tools_module
    from deerflow.mcp import cache as cache_module
    from deerflow.mcp import session_pool as session_pool_module
    from deerflow.mcp.client import build_servers_config
    from deerflow.mcp.session_pool import normalized_connection_fingerprint
    from deerflow.mcp.tools import ServerDiscoveryResult

    cfg = Path(os.environ["DEER_FLOW_EXTENSIONS_CONFIG_PATH"])
    calls = {"n": 0}

    async def _fake_by_server(*, extensions_config, server_names=None, session_pool=None, personal_user_id=None):
        calls["n"] += 1
        groups = {}
        for name, connection in build_servers_config(extensions_config).items():
            binding = None
            if connection.get("transport", "stdio") == "stdio":
                binding = session_pool.ensure_binding(name, normalized_connection_fingerprint(connection), domain="deployment")
            groups[name] = ServerDiscoveryResult(tools=("tool",), pool=session_pool if binding is not None else None, binding=binding)
        return groups

    tools_module.get_mcp_tools_by_server = _fake_by_server

    invalid = []
    for config in json.loads(os.environ["DEER_FLOW_INVALID_CONFIGS"]):
        cfg.write_text(json.dumps(config), encoding="utf-8")
        pool = session_pool_module.get_session_pool()
        pool.ensure_binding("A", "durable-fp", domain="deployment")
        result = cache_module.get_cached_mcp_tools()
        invalid.append({
            "result": len(result),
            "discovery_calls": calls["n"],
            "old_pool_retired": pool._retired,
            "pool_singleton_is_none": session_pool_module._pool is None,
        })

    cfg.write_text(os.environ["DEER_FLOW_VALID_CONFIG"], encoding="utf-8")
    recovered = cache_module.get_cached_mcp_tools()
    print(json.dumps({"invalid": invalid, "recovered": len(recovered), "total_calls": calls["n"]}))
    """
)

_INVALID_LEDGERS = [
    {"version": 2, "servers": {}},
    {"version": 1, "servers": {"A": "a" * 32 + "\n"}},
]


def _run_program(cfg: Path) -> dict:
    env = os.environ.copy()
    env["DEER_FLOW_EXTENSIONS_CONFIG_PATH"] = str(cfg)
    env["DEER_FLOW_INVALID_CONFIGS"] = json.dumps([{**_CONFIG, "mcpLifecycle": ledger} for ledger in _INVALID_LEDGERS])
    env["DEER_FLOW_VALID_CONFIG"] = json.dumps(_CONFIG)
    try:
        completed = subprocess.run(
            [sys.executable, "-c", _PROGRAM],
            cwd=str(Path(__file__).resolve().parent.parent),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("get_cached_mcp_tools() did not terminate on an invalid mcpLifecycle")
    assert completed.returncode == 0, f"worker failed ({completed.returncode})\n--- stdout ---\n{completed.stdout}\n--- stderr ---\n{completed.stderr}"
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_invalid_lifecycle_aborts_without_discovery_and_recovers_once_fixed(tmp_path):
    payload = _run_program(tmp_path / "extensions_config.json")

    # Discovery is never entered, and stale bindings are not reused.
    aborted = {"result": 0, "discovery_calls": 0, "old_pool_retired": True, "pool_singleton_is_none": True}
    assert payload["invalid"] == [aborted] * len(_INVALID_LEDGERS)
    assert payload["recovered"] == 1  # valid config initializes normally
    assert payload["total_calls"] == 1
