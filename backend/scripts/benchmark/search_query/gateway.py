"""Gateway clients for the search-query benchmark.

run.py imports these; nothing here is started on its own. By default the
production Gateway app is hosted inside the benchmark process, so no separate
server, login or token is needed. remote_gateway() connects to a Gateway that is
already running instead.
"""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import httpx


@contextmanager
def local_gateway(config: Path, home: Path) -> Iterator[httpx.Client]:
    """Host the production Gateway app in this process.

    Authentication is disabled (local mode, refused in production environments),
    and the runtime home is fresh so memory and threads from earlier runs cannot
    leak into this one. The variables are restored when the context exits.
    """
    home.mkdir(parents=True, exist_ok=True)
    env = {"DEER_FLOW_AUTH_DISABLED": "1", "DEER_FLOW_CONFIG_PATH": str(config.resolve()), "DEER_FLOW_HOME": str(home.resolve())}
    with patch.dict(os.environ, env):
        # Import after the environment is set: the app reads it at import and startup.
        from fastapi.testclient import TestClient

        from app.gateway.app import app

        with TestClient(app, base_url="http://gateway.local/api/") as client:
            yield client


@contextmanager
def remote_gateway(url: str) -> Iterator[httpx.Client]:
    """Connect to a running Gateway, authenticating with DEERFLOW_BENCHMARK_TOKEN if set."""
    token = os.getenv("DEERFLOW_BENCHMARK_TOKEN")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with httpx.Client(base_url=url.rstrip("/") + "/", headers=headers, timeout=180) as client:
        try:
            client.get("", timeout=5)  # any HTTP response proves the Gateway is listening
        except httpx.TransportError as exc:
            raise ConnectionError(f"Cannot reach the Gateway at {url}. Start it first, or omit --url to host it in this process.") from exc
        yield client
