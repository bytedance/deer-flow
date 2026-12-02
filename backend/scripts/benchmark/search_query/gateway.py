"""Gateway clients for the search-query benchmark.

run.py imports these; nothing here is started on its own. By default the
production Gateway app is hosted inside the benchmark process, so no separate
server, login or token is needed. remote_gateway() connects to a Gateway that is
already running instead.
"""

import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import httpx
import yaml

# Database keys that pick where data is stored; the run replaces them with its own SQLite file.
_STORAGE_KEYS = ("backend", "sqlite_dir", "postgres_url", "postgres_schema")


def isolated_config(config: Path, home: Path, directory: Path) -> Path:
    """Write a copy of *config* into *directory* whose storage lives under *home*.

    DEER_FLOW_HOME does not move the database: ``database.sqlite_dir`` resolves
    against the working directory, so every run would otherwise share the normal
    Gateway's ``deerflow.db``. The copy points the application database and the
    checkpointer at ``home/data`` and drops the legacy ``checkpointer`` section,
    which would take precedence for checkpoints. Other database tuning is kept.

    Memory is disabled too. Otherwise a finished case queues its backstory for
    memory extraction and later cases recall it, so scores would depend on case
    order and ``--limit``.

    The copy can hold literal credentials, so it is created owner-only (mode
    0600 on POSIX) and must not be written into the results directory.
    """
    data = yaml.safe_load(config.read_text(encoding="utf-8")) or {}
    database = {key: value for key, value in (data.get("database") or {}).items() if key not in _STORAGE_KEYS}
    data["database"] = {**database, "backend": "sqlite", "sqlite_dir": str((home / "data").resolve())}
    data.pop("checkpointer", None)
    data["memory"] = {**(data.get("memory") or {}), "enabled": False}
    target = directory / "config.yaml"
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        yaml.safe_dump(data, file, sort_keys=False, allow_unicode=True)
    return target


@contextmanager
def local_gateway(config: Path, home: Path) -> Iterator[httpx.Client]:
    """Host the production Gateway app in this process.

    Authentication is disabled (local mode, refused in production environments),
    and the runtime home and database are fresh so memory, threads and
    checkpoints from earlier runs or the normal Gateway cannot leak into this
    one. The effective config lives in a private temporary directory that is
    removed when the context exits, whether the run succeeds or fails; run.py
    records the source config's hash instead. The variables are restored too.
    """
    home.mkdir(parents=True, exist_ok=True)
    # mkdtemp creates the directory owner-only, so other users cannot list or read the copy.
    with tempfile.TemporaryDirectory(prefix="deerflow-search-query-") as private:
        run_config = isolated_config(config, home, Path(private))
        env = {"DEER_FLOW_AUTH_DISABLED": "1", "DEER_FLOW_CONFIG_PATH": str(run_config), "DEER_FLOW_HOME": str(home.resolve())}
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
