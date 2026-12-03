"""Unit tests for checkpointer config, packaging metadata, and factories."""

import sys
import tomllib
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from threading import Barrier, Event, Lock
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from packaging.requirements import Requirement

import deerflow.config.app_config as app_config_module
from deerflow.config.checkpointer_config import (
    CheckpointerConfig,
    ensure_config_loaded,
    get_checkpointer_config,
    load_checkpointer_config_from_dict,
    set_checkpointer_config,
)
from deerflow.config.database_config import DatabaseConfig
from deerflow.runtime.checkpointer import get_checkpointer, reset_checkpointer
from deerflow.runtime.checkpointer.provider import POSTGRES_INSTALL
from deerflow.runtime.store import get_store, reset_store
from deerflow.runtime.store.provider import POSTGRES_STORE_INSTALL


@pytest.fixture(autouse=True)
def reset_state():
    """Reset singleton state before each test."""
    app_config_module._app_config = None
    set_checkpointer_config(None)
    reset_checkpointer()
    reset_store()
    yield
    app_config_module._app_config = None
    set_checkpointer_config(None)
    reset_checkpointer()
    reset_store()


class _BlockingSingletonContext:
    def __init__(self, value: object, entered: Event, release: Event, stats: dict[str, object]):
        self._value = value
        self._entered = entered
        self._release = release
        self._stats = stats

    def __enter__(self):
        with self._stats["lock"]:
            self._stats["enters"] += 1
            self._entered.set()
        assert self._release.wait(timeout=3), "timed out waiting to release singleton initialization"
        return self._value

    def __exit__(self, exc_type, exc, tb):
        with self._stats["lock"]:
            self._stats["exits"] += 1
        return False


class _BlockingSingletonFactory:
    def __init__(self):
        self.value = object()
        self.entered = Event()
        self.release = Event()
        self.stats = {"enters": 0, "exits": 0, "lock": Lock()}

    def context_manager(self, _config):
        return _BlockingSingletonContext(self.value, self.entered, self.release, self.stats)

    def enter_count(self) -> int:
        with self.stats["lock"]:
            return self.stats["enters"]

    def exit_count(self) -> int:
        with self.stats["lock"]:
            return self.stats["exits"]


class _TrackingLock:
    def __init__(self):
        self._lock = Lock()
        self.acquired = Event()

    def acquire(self, *args, **kwargs):
        acquired = self._lock.acquire(*args, **kwargs)
        if acquired:
            self.acquired.set()
        return acquired

    def release(self):
        self._lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False

    def locked(self) -> bool:
        return self._lock.locked()


def _call_getter_concurrently(getter, workers: int = 8) -> list[object]:
    ready = Barrier(workers + 1)

    def worker():
        ready.wait(timeout=3)
        return getter()

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(worker) for _ in range(workers)]
        ready.wait(timeout=3)
        return [future.result(timeout=3) for future in futures]


# ---------------------------------------------------------------------------
# Config tests
# ---------------------------------------------------------------------------


class TestCheckpointerConfig:
    def test_load_memory_config(self):
        load_checkpointer_config_from_dict({"type": "memory"})
        config = get_checkpointer_config()
        assert config is not None
        assert config.type == "memory"
        assert config.connection_string is None

    def test_load_sqlite_config(self):
        load_checkpointer_config_from_dict({"type": "sqlite", "connection_string": "/tmp/test.db"})
        config = get_checkpointer_config()
        assert config is not None
        assert config.type == "sqlite"
        assert config.connection_string == "/tmp/test.db"

    def test_load_postgres_config(self):
        load_checkpointer_config_from_dict({"type": "postgres", "connection_string": "postgresql://localhost/db"})
        config = get_checkpointer_config()
        assert config is not None
        assert config.type == "postgres"
        assert config.connection_string == "postgresql://localhost/db"
        assert config.postgres_schema == ""

    def test_postgres_schema_accepts_valid_identifier(self):
        config = CheckpointerConfig(type="postgres", connection_string="postgresql://localhost/db", postgres_schema="deerflow")
        assert config.postgres_schema == "deerflow"

    @pytest.mark.parametrize("schema", ["1abc", "a b", "a;b", "a-b", "a" * 64, 'a"b', "MySchema", "Orders", "Public"])
    def test_postgres_schema_rejects_invalid_identifier(self, schema):
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            CheckpointerConfig(type="postgres", connection_string="postgresql://localhost/db", postgres_schema=schema)

    def test_default_connection_string_is_none(self):
        config = CheckpointerConfig(type="memory")
        assert config.connection_string is None

    def test_set_config_to_none(self):
        load_checkpointer_config_from_dict({"type": "memory"})
        set_checkpointer_config(None)
        assert get_checkpointer_config() is None

    def test_ensure_config_loaded_loads_app_config_when_uninitialized(self):
        def fake_get_app_config():
            load_checkpointer_config_from_dict({"type": "memory"})

        with patch("deerflow.config.app_config.get_app_config", side_effect=fake_get_app_config) as mock_get_app_config:
            ensure_config_loaded()

        mock_get_app_config.assert_called_once()
        config = get_checkpointer_config()
        assert config is not None
        assert config.type == "memory"

    def test_ensure_config_loaded_skips_explicit_config(self):
        load_checkpointer_config_from_dict({"type": "memory"})

        with patch("deerflow.config.app_config.get_app_config") as mock_get_app_config:
            ensure_config_loaded()

        mock_get_app_config.assert_not_called()

    def test_invalid_type_raises(self):
        with pytest.raises(Exception):
            load_checkpointer_config_from_dict({"type": "unknown"})

    def test_connection_string_description_matches_runtime_defaults(self):
        description = CheckpointerConfig.model_fields["connection_string"].description

        assert description is not None
        assert "Optional for sqlite" in description
        assert "defaults to 'store.db'" in description
        assert "Required for postgres" in description


class TestHarnessPackaging:
    def test_pyproject_declares_postgres_extra(self):
        pyproject_path = Path(__file__).resolve().parents[1] / "packages" / "harness" / "pyproject.toml"
        data = tomllib.loads(pyproject_path.read_text())

        optional_dependencies = data["project"]["optional-dependencies"]
        assert "postgres" in optional_dependencies
        assert optional_dependencies["postgres"] == [
            "asyncpg>=0.29",
            "langgraph-checkpoint-postgres>=3.1.3,<3.2",
            "psycopg[binary]>=3.3.3",
            "psycopg-pool>=3.3.0",
        ]

    def test_workspace_pyproject_forwards_postgres_extra_to_harness(self):
        pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
        data = tomllib.loads(pyproject_path.read_text())

        optional_dependencies = data["project"]["optional-dependencies"]
        assert optional_dependencies["postgres"] == ["deerflow-harness[postgres]"]

    def test_pyproject_declares_requests_dependency(self):
        """The harness imports requests directly, so it must require it directly.

        ``deerflow.community.aio_sandbox.backend`` and ``remote_backend`` both
        import ``requests`` at module scope. Leaving it to arrive transitively
        makes the harness break as soon as the package that happens to pull it
        in changes its own dependencies.
        """
        pyproject_path = Path(__file__).resolve().parents[1] / "packages" / "harness" / "pyproject.toml"
        data = tomllib.loads(pyproject_path.read_text())

        requirements = {Requirement(dependency).name: Requirement(dependency) for dependency in data["project"]["dependencies"]}
        assert "requests" in requirements, "requests must be a direct harness dependency"
        specifier = requirements["requests"].specifier
        assert any(spec.operator in (">=", "==", "~=") for spec in specifier), "requests must declare a lower bound, not a bare requirement"
        assert specifier.contains("2.33.1"), "the declared floor must admit the version the lockfile resolves and the tests run against"

    def test_postgres_missing_dependency_messages_recommend_package_extra(self):
        assert "deerflow-harness[postgres]" in POSTGRES_INSTALL
        assert "deerflow-harness[postgres]" in POSTGRES_STORE_INSTALL
        assert "uv sync --all-packages --extra postgres" in POSTGRES_INSTALL
        assert "uv sync --all-packages --extra postgres" in POSTGRES_STORE_INSTALL


# ---------------------------------------------------------------------------
# Factory tests
# ---------------------------------------------------------------------------


class TestGetCheckpointer:
    def test_returns_in_memory_saver_when_not_configured(self):
        """get_checkpointer should return InMemorySaver when not configured."""
        from langgraph.checkpoint.memory import InMemorySaver

        with patch("deerflow.runtime.checkpointer.provider.get_app_config", side_effect=FileNotFoundError):
            cp = get_checkpointer()
        assert cp is not None
        assert isinstance(cp, InMemorySaver)

    def test_memory_returns_in_memory_saver(self):
        load_checkpointer_config_from_dict({"type": "memory"})
        from langgraph.checkpoint.memory import InMemorySaver

        cp = get_checkpointer()
        assert isinstance(cp, InMemorySaver)

    def test_memory_singleton(self):
        load_checkpointer_config_from_dict({"type": "memory"})
        cp1 = get_checkpointer()
        cp2 = get_checkpointer()
        assert cp1 is cp2

    def test_reset_clears_singleton(self):
        load_checkpointer_config_from_dict({"type": "memory"})
        cp1 = get_checkpointer()
        reset_checkpointer()
        cp2 = get_checkpointer()
        assert cp1 is not cp2

    def test_sqlite_raises_when_package_missing(self):
        load_checkpointer_config_from_dict({"type": "sqlite", "connection_string": "/tmp/test.db"})
        with patch.dict(sys.modules, {"langgraph.checkpoint.sqlite": None}):
            reset_checkpointer()
            with pytest.raises(ImportError, match="langgraph-checkpoint-sqlite"):
                get_checkpointer()

    def test_postgres_raises_when_package_missing(self):
        load_checkpointer_config_from_dict({"type": "postgres", "connection_string": "postgresql://localhost/db"})
        with patch.dict(sys.modules, {"langgraph.checkpoint.postgres": None}):
            reset_checkpointer()
            with pytest.raises(ImportError, match="langgraph-checkpoint-postgres"):
                get_checkpointer()

    def test_postgres_raises_when_connection_string_missing(self):
        load_checkpointer_config_from_dict({"type": "postgres"})
        mock_saver = MagicMock()
        mock_module = MagicMock()
        mock_module.PostgresSaver = mock_saver
        with patch.dict(sys.modules, {"langgraph.checkpoint.postgres": mock_module}):
            reset_checkpointer()
            with pytest.raises(ValueError, match="connection_string is required"):
                get_checkpointer()

    def test_sqlite_creates_saver(self):
        """SQLite checkpointer is created when package is available."""
        load_checkpointer_config_from_dict({"type": "sqlite", "connection_string": "/tmp/test.db"})

        mock_saver_instance = MagicMock()
        mock_cm = MagicMock()
        mock_cm.__enter__ = MagicMock(return_value=mock_saver_instance)
        mock_cm.__exit__ = MagicMock(return_value=False)

        mock_saver_cls = MagicMock()
        mock_saver_cls.from_conn_string = MagicMock(return_value=mock_cm)

        mock_module = MagicMock()
        mock_module.SqliteSaver = mock_saver_cls

        with patch.dict(sys.modules, {"langgraph.checkpoint.sqlite": mock_module}):
            reset_checkpointer()
            cp = get_checkpointer()

        assert cp is mock_saver_instance
        mock_saver_cls.from_conn_string.assert_called_once()
        mock_saver_instance.setup.assert_called_once()

    def test_sqlite_creates_parent_dir(self):
        """Sync SQLite checkpointer should call ensure_sqlite_parent_dir before connecting.

        This mirrors the async checkpointer's behaviour and prevents
        'sqlite3.OperationalError: unable to open database file' when the
        parent directory for the database file does not yet exist (e.g. when
        using the harness package from an external virtualenv where the
        .deer-flow directory has not been created).
        """
        load_checkpointer_config_from_dict({"type": "sqlite", "connection_string": "relative/test.db"})

        mock_saver_instance = MagicMock()
        mock_cm = MagicMock()
        mock_cm.__enter__ = MagicMock(return_value=mock_saver_instance)
        mock_cm.__exit__ = MagicMock(return_value=False)

        mock_saver_cls = MagicMock()
        mock_saver_cls.from_conn_string = MagicMock(return_value=mock_cm)

        mock_module = MagicMock()
        mock_module.SqliteSaver = mock_saver_cls

        with (
            patch.dict(sys.modules, {"langgraph.checkpoint.sqlite": mock_module}),
            patch("deerflow.runtime.checkpointer.provider.ensure_sqlite_parent_dir") as mock_ensure,
            patch(
                "deerflow.runtime.checkpointer.provider.resolve_sqlite_conn_str",
                return_value="/tmp/resolved/relative/test.db",
            ),
        ):
            reset_checkpointer()
            cp = get_checkpointer()

        assert cp is mock_saver_instance
        mock_ensure.assert_called_once_with("/tmp/resolved/relative/test.db")
        mock_saver_cls.from_conn_string.assert_called_once_with("/tmp/resolved/relative/test.db")

    def test_sqlite_ensure_parent_dir_before_connect(self):
        """ensure_sqlite_parent_dir must be called before from_conn_string."""
        load_checkpointer_config_from_dict({"type": "sqlite", "connection_string": "relative/test.db"})

        call_order = []

        mock_saver_instance = MagicMock()
        mock_cm = MagicMock()
        mock_cm.__enter__ = MagicMock(return_value=mock_saver_instance)
        mock_cm.__exit__ = MagicMock(return_value=False)

        mock_saver_cls = MagicMock()
        mock_saver_cls.from_conn_string = MagicMock(side_effect=lambda *a, **kw: (call_order.append("connect"), mock_cm)[1])

        mock_module = MagicMock()
        mock_module.SqliteSaver = mock_saver_cls

        def record_ensure(*a, **kw):
            call_order.append("ensure")

        with (
            patch.dict(sys.modules, {"langgraph.checkpoint.sqlite": mock_module}),
            patch(
                "deerflow.runtime.checkpointer.provider.ensure_sqlite_parent_dir",
                side_effect=record_ensure,
            ),
            patch(
                "deerflow.runtime.checkpointer.provider.resolve_sqlite_conn_str",
                return_value="/tmp/resolved/relative/test.db",
            ),
        ):
            reset_checkpointer()
            get_checkpointer()

        assert call_order == ["ensure", "connect"]

    def test_postgres_creates_saver(self):
        """Postgres checkpointer is created when packages are available."""
        load_checkpointer_config_from_dict({"type": "postgres", "connection_string": "postgresql://localhost/db"})

        mock_saver_instance = MagicMock()
        mock_cm = MagicMock()
        mock_cm.__enter__ = MagicMock(return_value=mock_saver_instance)
        mock_cm.__exit__ = MagicMock(return_value=False)

        mock_saver_cls = MagicMock()
        mock_saver_cls.from_conn_string = MagicMock(return_value=mock_cm)

        mock_pg_module = MagicMock()
        mock_pg_module.PostgresSaver = mock_saver_cls

        with patch.dict(sys.modules, {"langgraph.checkpoint.postgres": mock_pg_module}):
            reset_checkpointer()
            cp = get_checkpointer()

        assert cp is mock_saver_instance
        mock_saver_cls.from_conn_string.assert_called_once_with("postgresql://localhost/db")
        mock_saver_instance.setup.assert_called_once()

    def test_postgres_schema_creates_schema_and_sets_search_path(self):
        """Sync Postgres checkpointer should create schema before setup."""
        load_checkpointer_config_from_dict({"type": "postgres", "connection_string": "postgresql://localhost/db", "postgres_schema": "deerflow"})

        mock_saver_instance = MagicMock()
        mock_cm = MagicMock()
        mock_cm.__enter__ = MagicMock(return_value=mock_saver_instance)
        mock_cm.__exit__ = MagicMock(return_value=False)

        mock_saver_cls = MagicMock()
        mock_saver_cls.from_conn_string = MagicMock(return_value=mock_cm)

        mock_pg_module = MagicMock()
        mock_pg_module.PostgresSaver = mock_saver_cls

        mock_conn = MagicMock()
        mock_psycopg = MagicMock()
        mock_psycopg.connect.return_value = mock_conn

        with (
            patch.dict(sys.modules, {"langgraph.checkpoint.postgres": mock_pg_module}),
            patch.dict(sys.modules, {"psycopg": mock_psycopg}),
        ):
            reset_checkpointer()
            cp = get_checkpointer()

        assert cp is mock_saver_instance
        mock_psycopg.connect.assert_called_once_with("postgresql://localhost/db", autocommit=True)
        mock_conn.execute.assert_called_once_with('CREATE SCHEMA IF NOT EXISTS "deerflow"')
        # psycopg 3 __exit__ does not close(); the sync path must close explicitly.
        mock_conn.close.assert_called_once_with()
        called_dsn = mock_saver_cls.from_conn_string.call_args.args[0]
        assert "options=-c%20search_path%3Ddeerflow" in called_dsn
        mock_saver_instance.setup.assert_called_once()

    def test_store_postgres_schema_creates_schema_and_sets_search_path(self):
        """Sync Postgres store should use the legacy checkpointer schema."""
        load_checkpointer_config_from_dict({"type": "postgres", "connection_string": "postgresql://localhost/db", "postgres_schema": "deerflow"})

        mock_store_instance = MagicMock()
        mock_cm = MagicMock()
        mock_cm.__enter__ = MagicMock(return_value=mock_store_instance)
        mock_cm.__exit__ = MagicMock(return_value=False)

        mock_store_cls = MagicMock()
        mock_store_cls.from_conn_string = MagicMock(return_value=mock_cm)

        mock_pg_module = MagicMock()
        mock_pg_module.PostgresStore = mock_store_cls

        mock_conn = MagicMock()
        mock_psycopg = MagicMock()
        mock_psycopg.connect.return_value = mock_conn

        with (
            patch.dict(sys.modules, {"langgraph.store.postgres": mock_pg_module}),
            patch.dict(sys.modules, {"psycopg": mock_psycopg}),
        ):
            reset_store()
            store = get_store()

        assert store is mock_store_instance
        mock_psycopg.connect.assert_called_once_with("postgresql://localhost/db", autocommit=True)
        mock_conn.execute.assert_called_once_with('CREATE SCHEMA IF NOT EXISTS "deerflow"')
        # psycopg 3 __exit__ does not close(); the sync path must close explicitly.
        mock_conn.close.assert_called_once_with()
        called_dsn = mock_store_cls.from_conn_string.call_args.args[0]
        assert "options=-c%20search_path%3Ddeerflow" in called_dsn
        mock_store_instance.setup.assert_called_once()


class TestSyncSingletonThreadSafety:
    def test_store_reset_clears_singleton(self):
        load_checkpointer_config_from_dict({"type": "memory"})
        store1 = get_store()
        reset_store()
        store2 = get_store()
        assert store1 is not store2

    def test_concurrent_checkpointer_getter_creates_one_instance(self):
        load_checkpointer_config_from_dict({"type": "memory"})
        factory = _BlockingSingletonFactory()

        with patch("deerflow.runtime.checkpointer.provider._sync_checkpointer_cm", side_effect=factory.context_manager):
            futures_started = ThreadPoolExecutor(max_workers=1)
            try:
                result_future = futures_started.submit(_call_getter_concurrently, get_checkpointer)
                assert factory.entered.wait(timeout=3)
                factory.release.wait(timeout=0.05)
                factory.release.set()
                results = result_future.result(timeout=3)
            finally:
                futures_started.shutdown(wait=True)

        assert all(result is factory.value for result in results)
        assert factory.enter_count() == 1

    def test_concurrent_store_getter_creates_one_instance(self):
        load_checkpointer_config_from_dict({"type": "memory"})
        factory = _BlockingSingletonFactory()

        with patch("deerflow.runtime.store.provider._sync_store_cm", side_effect=factory.context_manager):
            futures_started = ThreadPoolExecutor(max_workers=1)
            try:
                result_future = futures_started.submit(_call_getter_concurrently, get_store)
                assert factory.entered.wait(timeout=3)
                factory.release.wait(timeout=0.05)
                factory.release.set()
                results = result_future.result(timeout=3)
            finally:
                futures_started.shutdown(wait=True)

        assert all(result is factory.value for result in results)
        assert factory.enter_count() == 1

    def test_checkpointer_loads_config_outside_singleton_lock(self):
        tracking_lock = _TrackingLock()

        def fake_ensure_config_loaded():
            assert not tracking_lock.locked()
            load_checkpointer_config_from_dict({"type": "memory"})

        with (
            patch("deerflow.runtime.checkpointer.provider._checkpointer_lock", tracking_lock),
            patch("deerflow.runtime.checkpointer.provider.ensure_config_loaded", side_effect=fake_ensure_config_loaded),
        ):
            checkpointer = get_checkpointer()

        assert checkpointer is not None
        assert tracking_lock.acquired.is_set()

    def test_store_loads_config_outside_singleton_lock(self):
        tracking_lock = _TrackingLock()

        def fake_ensure_config_loaded():
            assert not tracking_lock.locked()
            load_checkpointer_config_from_dict({"type": "memory"})

        with (
            patch("deerflow.runtime.store.provider._store_lock", tracking_lock),
            patch("deerflow.runtime.store.provider.ensure_config_loaded", side_effect=fake_ensure_config_loaded),
        ):
            store = get_store()

        assert store is not None
        assert tracking_lock.acquired.is_set()

    def test_checkpointer_reset_waits_for_initialization(self):
        load_checkpointer_config_from_dict({"type": "memory"})
        factory = _BlockingSingletonFactory()

        with (
            patch("deerflow.runtime.checkpointer.provider._sync_checkpointer_cm", side_effect=factory.context_manager),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            get_future = executor.submit(get_checkpointer)
            assert factory.entered.wait(timeout=3)

            reset_started = Event()

            def reset_worker():
                reset_started.set()
                reset_checkpointer()

            reset_future = executor.submit(reset_worker)
            assert reset_started.wait(timeout=3)
            factory.release.wait(timeout=0.05)

            assert not reset_future.done()
            assert factory.exit_count() == 0

            factory.release.set()
            assert get_future.result(timeout=3) is factory.value
            reset_future.result(timeout=3)

        assert factory.exit_count() == 1

    def test_store_reset_waits_for_initialization(self):
        load_checkpointer_config_from_dict({"type": "memory"})
        factory = _BlockingSingletonFactory()

        with (
            patch("deerflow.runtime.store.provider._sync_store_cm", side_effect=factory.context_manager),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            get_future = executor.submit(get_store)
            assert factory.entered.wait(timeout=3)

            reset_started = Event()

            def reset_worker():
                reset_started.set()
                reset_store()

            reset_future = executor.submit(reset_worker)
            assert reset_started.wait(timeout=3)
            factory.release.wait(timeout=0.05)

            assert not reset_future.done()
            assert factory.exit_count() == 0

            factory.release.set()
            assert get_future.result(timeout=3) is factory.value
            reset_future.result(timeout=3)

        assert factory.exit_count() == 1


class TestAsyncCheckpointer:
    @pytest.mark.anyio
    async def test_sqlite_creates_parent_dir_via_to_thread(self):
        """Async SQLite setup should move mkdir off the event loop."""
        from deerflow.runtime.checkpointer.async_provider import _prepare_sqlite_checkpointer_path, make_checkpointer

        mock_config = MagicMock()
        mock_config.checkpointer = CheckpointerConfig(type="sqlite", connection_string="relative/test.db")

        mock_saver = AsyncMock()
        mock_cm = AsyncMock()
        mock_cm.__aenter__.return_value = mock_saver
        mock_cm.__aexit__.return_value = False

        mock_saver_cls = MagicMock()
        mock_saver_cls.from_conn_string.return_value = mock_cm

        mock_module = MagicMock()
        mock_module.AsyncSqliteSaver = mock_saver_cls

        with (
            patch("deerflow.runtime.checkpointer.async_provider.get_app_config", return_value=mock_config),
            patch.dict(sys.modules, {"langgraph.checkpoint.sqlite.aio": mock_module}),
            patch(
                "deerflow.runtime.checkpointer.async_provider.asyncio.to_thread",
                new_callable=AsyncMock,
                return_value="/tmp/resolved/test.db",
            ) as mock_to_thread,
        ):
            async with make_checkpointer() as saver:
                assert saver is mock_saver

        mock_to_thread.assert_awaited_once()
        called_fn, called_path = mock_to_thread.await_args.args
        assert called_fn is _prepare_sqlite_checkpointer_path
        assert called_path == "relative/test.db"
        mock_saver_cls.from_conn_string.assert_called_once_with("/tmp/resolved/test.db")
        mock_saver.setup.assert_awaited_once()

    @pytest.mark.anyio
    async def test_postgres_uses_connection_pool(self):
        """Async postgres checkpointer should use AsyncConnectionPool, not a single connection."""
        from deerflow.runtime.checkpointer.async_provider import make_checkpointer

        mock_config = MagicMock()
        mock_config.checkpointer = CheckpointerConfig(type="postgres", connection_string="postgresql://localhost/db", postgres_schema="deerflow")

        mock_saver = AsyncMock()

        mock_saver_cls = MagicMock(return_value=mock_saver)

        mock_pool_instance = AsyncMock()
        mock_pool_instance.__aenter__.return_value = mock_pool_instance
        mock_pool_instance.__aexit__.return_value = False
        mock_conn = AsyncMock()
        mock_conn_cm = AsyncMock()
        mock_conn_cm.__aenter__.return_value = mock_conn
        mock_conn_cm.__aexit__.return_value = False
        mock_pool_instance.connection = MagicMock(return_value=mock_conn_cm)

        mock_pool_cls = MagicMock(return_value=mock_pool_instance)
        mock_pool_cls.check_connection = AsyncMock()
        mock_dict_row = MagicMock()

        mock_pg_module = MagicMock()
        mock_pg_module.AsyncPostgresSaver = mock_saver_cls

        mock_psycopg_rows = MagicMock()
        mock_psycopg_rows.dict_row = mock_dict_row

        with (
            patch("deerflow.runtime.checkpointer.async_provider.get_app_config", return_value=mock_config),
            patch.dict(sys.modules, {"langgraph.checkpoint.postgres.aio": mock_pg_module}),
            patch.dict(sys.modules, {"psycopg.rows": mock_psycopg_rows}),
            patch.dict(sys.modules, {"psycopg_pool": MagicMock(AsyncConnectionPool=mock_pool_cls)}),
        ):
            # AsyncConnectionPool() is a callable that returns mock_pool_instance
            # We need the constructor to be an async context manager
            async with make_checkpointer() as saver:
                assert saver is mock_saver

        # Verify the pool was constructed with check Connection
        mock_pool_cls.assert_called_once()
        call_kwargs = mock_pool_cls.call_args
        # search_path is injected into the DSN (merged with any existing libpq
        # options), not via kwargs["options"] which would clobber DSN options.
        assert "options=-c%20search_path%3Ddeerflow" in call_kwargs[0][0]
        assert call_kwargs[1]["check"] is mock_pool_cls.check_connection
        assert "options" not in call_kwargs[1]["kwargs"]
        mock_conn.execute.assert_awaited_once_with('CREATE SCHEMA IF NOT EXISTS "deerflow"')

        # Verify saver was constructed with the pool (not via from_conn_string)
        mock_saver_cls.assert_called_once_with(conn=mock_pool_instance)
        mock_saver.setup.assert_awaited_once()

    @pytest.mark.anyio
    async def test_database_postgres_uses_connection_pool(self):
        """Unified database postgres path should use AsyncConnectionPool with keepalive."""
        from deerflow.config.database_config import DatabaseConfig
        from deerflow.runtime.checkpointer.async_provider import make_checkpointer

        db_config = DatabaseConfig(backend="postgres", postgres_url="postgresql://localhost/db", postgres_schema="deerflow")
        mock_config = MagicMock()
        mock_config.checkpointer = None
        mock_config.database = db_config

        mock_saver = AsyncMock()

        mock_saver_cls = MagicMock(return_value=mock_saver)

        mock_pool_instance = AsyncMock()
        mock_pool_instance.__aenter__.return_value = mock_pool_instance
        mock_pool_instance.__aexit__.return_value = False
        mock_conn = AsyncMock()
        mock_conn_cm = AsyncMock()
        mock_conn_cm.__aenter__.return_value = mock_conn
        mock_conn_cm.__aexit__.return_value = False
        mock_pool_instance.connection = MagicMock(return_value=mock_conn_cm)

        mock_pool_cls = MagicMock(return_value=mock_pool_instance)
        mock_pool_cls.check_connection = AsyncMock()
        mock_dict_row = MagicMock()

        mock_pg_module = MagicMock()
        mock_pg_module.AsyncPostgresSaver = mock_saver_cls

        mock_psycopg_rows = MagicMock()
        mock_psycopg_rows.dict_row = mock_dict_row

        with (
            patch("deerflow.runtime.checkpointer.async_provider.get_app_config", return_value=mock_config),
            patch.dict(sys.modules, {"langgraph.checkpoint.postgres.aio": mock_pg_module}),
            patch.dict(sys.modules, {"psycopg.rows": mock_psycopg_rows}),
            patch.dict(sys.modules, {"psycopg_pool": MagicMock(AsyncConnectionPool=mock_pool_cls)}),
        ):
            async with make_checkpointer() as saver:
                assert saver is mock_saver

        mock_pool_cls.assert_called_once()
        call_kwargs = mock_pool_cls.call_args
        assert "options=-c%20search_path%3Ddeerflow" in call_kwargs[0][0]
        assert call_kwargs[1]["check"] is mock_pool_cls.check_connection
        assert "options" not in call_kwargs[1]["kwargs"]
        mock_conn.execute.assert_awaited_once_with('CREATE SCHEMA IF NOT EXISTS "deerflow"')

        mock_saver_cls.assert_called_once_with(conn=mock_pool_instance)
        mock_saver.setup.assert_awaited_once()

    @pytest.mark.anyio
    async def test_database_sqlite_creates_parent_dir_via_to_thread(self):
        """Unified database SQLite setup should also move path IO off the event loop."""
        from deerflow.config.database_config import DatabaseConfig
        from deerflow.runtime.checkpointer.async_provider import _prepare_database_sqlite_checkpointer_path, make_checkpointer

        db_config = DatabaseConfig(backend="sqlite", sqlite_dir="relative-data")
        mock_config = MagicMock()
        mock_config.checkpointer = None
        mock_config.database = db_config

        mock_saver = AsyncMock()
        mock_cm = AsyncMock()
        mock_cm.__aenter__.return_value = mock_saver
        mock_cm.__aexit__.return_value = False

        mock_saver_cls = MagicMock()
        mock_saver_cls.from_conn_string.return_value = mock_cm

        mock_module = MagicMock()
        mock_module.AsyncSqliteSaver = mock_saver_cls

        with (
            patch("deerflow.runtime.checkpointer.async_provider.get_app_config", return_value=mock_config),
            patch.dict(sys.modules, {"langgraph.checkpoint.sqlite.aio": mock_module}),
            patch(
                "deerflow.runtime.checkpointer.async_provider.asyncio.to_thread",
                new_callable=AsyncMock,
                return_value="/tmp/data/deerflow.db",
            ) as mock_to_thread,
        ):
            async with make_checkpointer() as saver:
                assert saver is mock_saver

        mock_to_thread.assert_awaited_once()
        called_fn, called_db_config = mock_to_thread.await_args.args
        assert called_fn is _prepare_database_sqlite_checkpointer_path
        assert called_db_config is db_config
        mock_saver_cls.from_conn_string.assert_called_once_with("/tmp/data/deerflow.db")
        mock_saver.setup.assert_awaited_once()


class TestAsyncStore:
    @pytest.mark.anyio
    async def test_postgres_schema_creates_schema_and_sets_search_path(self):
        """Async Postgres store should use the legacy checkpointer schema."""
        from deerflow.runtime.store.async_provider import make_store

        mock_config = MagicMock()
        mock_config.checkpointer = CheckpointerConfig(type="postgres", connection_string="postgresql://localhost/db", postgres_schema="deerflow")

        mock_store = AsyncMock()
        mock_cm = AsyncMock()
        mock_cm.__aenter__.return_value = mock_store
        mock_cm.__aexit__.return_value = False

        mock_store_cls = MagicMock()
        mock_store_cls.from_conn_string.return_value = mock_cm

        mock_pg_module = MagicMock()
        mock_pg_module.AsyncPostgresStore = mock_store_cls

        mock_conn = AsyncMock()
        mock_async_connection = MagicMock()
        mock_async_connection.connect = AsyncMock(return_value=mock_conn)
        mock_psycopg = MagicMock()
        mock_psycopg.AsyncConnection = mock_async_connection

        with (
            patch.dict(sys.modules, {"langgraph.store.postgres.aio": mock_pg_module}),
            patch.dict(sys.modules, {"psycopg": mock_psycopg}),
        ):
            async with make_store(mock_config) as store:
                assert store is mock_store

        mock_async_connection.connect.assert_awaited_once_with("postgresql://localhost/db", autocommit=True)
        mock_conn.execute.assert_awaited_once_with('CREATE SCHEMA IF NOT EXISTS "deerflow"')
        mock_conn.close.assert_awaited_once()
        called_dsn = mock_store_cls.from_conn_string.call_args.args[0]
        assert "options=-c%20search_path%3Ddeerflow" in called_dsn
        mock_store.setup.assert_awaited_once()

    @pytest.mark.anyio
    async def test_database_postgres_schema_creates_schema_and_sets_search_path(self):
        """Unified database postgres store should use database.postgres_schema."""
        from deerflow.config.database_config import DatabaseConfig
        from deerflow.runtime.store.async_provider import make_store

        mock_config = MagicMock()
        mock_config.checkpointer = None
        mock_config.database = DatabaseConfig(backend="postgres", postgres_url="postgresql://localhost/db", postgres_schema="deerflow")

        mock_store = AsyncMock()
        mock_cm = AsyncMock()
        mock_cm.__aenter__.return_value = mock_store
        mock_cm.__aexit__.return_value = False

        mock_store_cls = MagicMock()
        mock_store_cls.from_conn_string.return_value = mock_cm

        mock_pg_module = MagicMock()
        mock_pg_module.AsyncPostgresStore = mock_store_cls

        mock_conn = AsyncMock()
        mock_async_connection = MagicMock()
        mock_async_connection.connect = AsyncMock(return_value=mock_conn)
        mock_psycopg = MagicMock()
        mock_psycopg.AsyncConnection = mock_async_connection

        with (
            patch.dict(sys.modules, {"langgraph.store.postgres.aio": mock_pg_module}),
            patch.dict(sys.modules, {"psycopg": mock_psycopg}),
        ):
            async with make_store(mock_config) as store:
                assert store is mock_store

        mock_async_connection.connect.assert_awaited_once_with("postgresql://localhost/db", autocommit=True)
        mock_conn.execute.assert_awaited_once_with('CREATE SCHEMA IF NOT EXISTS "deerflow"')
        mock_conn.close.assert_awaited_once()
        called_dsn = mock_store_cls.from_conn_string.call_args.args[0]
        assert "options=-c%20search_path%3Ddeerflow" in called_dsn
        mock_store.setup.assert_awaited_once()


class TestCheckpointerDatabaseConfig:
    """The sync checkpointer must follow the unified ``database`` section when no
    legacy ``checkpointer`` section is configured — matching the async
    ``make_checkpointer`` factory and the sync Store provider.

    Regression: ``get_checkpointer`` / ``checkpointer_context`` previously read
    only the legacy ``checkpointer`` section and fell back to ``InMemorySaver``,
    silently ignoring ``database``. Embedded callers (``DeerFlowClient``) and the
    TUI then persisted Store rows to sqlite/postgres while checkpoints went to an
    in-memory saver and were lost on exit.
    """

    def test_sync_checkpointer_context_uses_database_config(self):
        """The one-shot sync checkpointer factory must follow unified database config."""
        from deerflow.runtime.checkpointer.provider import checkpointer_context

        app_config = SimpleNamespace(
            checkpointer=None,
            database=DatabaseConfig(backend="postgres", postgres_url="postgresql://localhost/db"),
        )
        expected = object()
        factory = MagicMock(return_value=nullcontext(expected))

        with (
            patch("deerflow.runtime.checkpointer.provider.get_app_config", return_value=app_config),
            patch("deerflow.runtime.checkpointer.provider._sync_checkpointer_cm", factory),
            checkpointer_context() as cp,
        ):
            assert cp is expected

        resolved = factory.call_args.args[0]
        assert resolved.type == "postgres"
        assert resolved.connection_string == "postgresql://localhost/db"

    def test_sync_checkpointer_context_uses_sqlite_database_config(self, tmp_path):
        """The one-shot sync checkpointer factory must resolve the sqlite branch too, not just postgres."""
        from deerflow.runtime.checkpointer.provider import checkpointer_context

        db_config = DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path))
        app_config = SimpleNamespace(checkpointer=None, database=db_config)
        expected = object()
        factory = MagicMock(return_value=nullcontext(expected))

        with (
            patch("deerflow.runtime.checkpointer.provider.get_app_config", return_value=app_config),
            patch("deerflow.runtime.checkpointer.provider._sync_checkpointer_cm", factory),
            checkpointer_context() as cp,
        ):
            assert cp is expected

        resolved = factory.call_args.args[0]
        assert resolved.type == "sqlite"
        assert resolved.connection_string == db_config.checkpointer_sqlite_path

    def test_sync_checkpointer_strips_driver_suffix_without_schema(self):
        """A SQLAlchemy ``+asyncpg`` URL must reach libpq as a bare DSN when no schema is set."""
        from deerflow.runtime.checkpointer.provider import checkpointer_context

        app_config = SimpleNamespace(
            checkpointer=None,
            database=DatabaseConfig(backend="postgres", postgres_url="postgresql+asyncpg://localhost/db"),
        )
        mock_saver_cls = MagicMock()
        mock_saver_cls.from_conn_string.return_value = nullcontext(MagicMock())

        with (
            patch("deerflow.runtime.checkpointer.provider.get_app_config", return_value=app_config),
            patch.dict(sys.modules, {"langgraph.checkpoint.postgres": MagicMock(PostgresSaver=mock_saver_cls)}),
            checkpointer_context(),
        ):
            pass

        mock_saver_cls.from_conn_string.assert_called_once_with("postgresql://localhost/db")

    def test_sync_checkpointer_singleton_uses_database_config(self):
        """The cached sync checkpointer factory must resolve database config before locking."""
        app_config = SimpleNamespace(
            checkpointer=None,
            database=DatabaseConfig(backend="postgres", postgres_url="postgresql://localhost/db"),
        )
        expected = object()
        factory = MagicMock(return_value=nullcontext(expected))

        with (
            patch("deerflow.runtime.checkpointer.provider.ensure_config_loaded"),
            patch("deerflow.runtime.checkpointer.provider.get_app_config", return_value=app_config),
            patch("deerflow.runtime.checkpointer.provider._sync_checkpointer_cm", factory),
        ):
            assert get_checkpointer() is expected

        resolved = factory.call_args.args[0]
        assert resolved.type == "postgres"
        assert resolved.connection_string == "postgresql://localhost/db"

    def test_sync_checkpointer_falls_back_to_memory_when_config_file_is_missing(self):
        """The sync checkpointer keeps its no-config fallback for embedded callers."""
        from langgraph.checkpoint.memory import InMemorySaver

        with (
            patch("deerflow.runtime.checkpointer.provider.ensure_config_loaded"),
            patch("deerflow.runtime.checkpointer.provider.get_checkpointer_config", return_value=None),
            patch("deerflow.runtime.checkpointer.provider.get_app_config", side_effect=FileNotFoundError),
        ):
            assert isinstance(get_checkpointer(), InMemorySaver)

    def test_legacy_checkpointer_config_takes_precedence(self):
        """Backward-compatible checkpointer config must override database."""
        from deerflow.runtime.checkpointer.provider import checkpointer_context

        app_config = SimpleNamespace(
            checkpointer=CheckpointerConfig(type="memory"),
            database=DatabaseConfig(backend="postgres", postgres_url="postgresql://localhost/db"),
        )
        expected = object()
        factory = MagicMock(return_value=nullcontext(expected))

        with (
            patch("deerflow.runtime.checkpointer.provider.get_app_config", return_value=app_config),
            patch("deerflow.runtime.checkpointer.provider._sync_checkpointer_cm", factory),
            checkpointer_context() as cp,
        ):
            assert cp is expected

        resolved = factory.call_args.args[0]
        assert resolved.type == "memory"
        assert resolved.connection_string is None

    def test_explicit_memory_database_uses_in_memory_saver(self):
        """Explicit memory mode remains an intentional non-persistent checkpointer."""
        from langgraph.checkpoint.memory import InMemorySaver

        from deerflow.runtime.checkpointer.provider import checkpointer_context

        app_config = SimpleNamespace(checkpointer=None, database=DatabaseConfig(backend="memory"))

        with (
            patch("deerflow.runtime.checkpointer.provider.get_app_config", return_value=app_config),
            checkpointer_context() as cp,
        ):
            assert isinstance(cp, InMemorySaver)


class TestStoreDatabaseConfig:
    def test_sync_store_falls_back_to_memory_when_config_file_is_missing(self):
        """The sync Store keeps its no-config fallback for embedded callers."""
        from langgraph.store.memory import InMemoryStore

        with (
            patch("deerflow.runtime.store.provider.ensure_config_loaded"),
            patch("deerflow.runtime.store.provider.get_checkpointer_config", return_value=None),
            patch("deerflow.runtime.store.provider.get_app_config", side_effect=FileNotFoundError),
        ):
            assert isinstance(get_store(), InMemoryStore)

    @pytest.mark.anyio
    async def test_async_postgres_store_uses_database_config(self, caplog):
        """Unified database postgres config must not fall back to InMemoryStore."""
        from deerflow.runtime.store.async_provider import make_store

        caplog.set_level("WARNING", logger="deerflow.runtime.store.async_provider")
        app_config = SimpleNamespace(
            checkpointer=None,
            database=DatabaseConfig(backend="postgres", postgres_url="postgresql://localhost/db"),
        )
        mock_store = AsyncMock()
        mock_cm = AsyncMock()
        mock_cm.__aenter__.return_value = mock_store
        mock_cm.__aexit__.return_value = False
        mock_store_cls = MagicMock()
        mock_store_cls.from_conn_string.return_value = mock_cm
        mock_module = MagicMock(AsyncPostgresStore=mock_store_cls)

        with patch.dict(sys.modules, {"langgraph.store.postgres.aio": mock_module}):
            async with make_store(app_config) as store:
                assert store is mock_store

        mock_store_cls.from_conn_string.assert_called_once_with("postgresql://localhost/db")
        mock_store.setup.assert_awaited_once()
        assert "No 'checkpointer' section" not in caplog.text

    @pytest.mark.anyio
    async def test_async_store_strips_driver_suffix_without_schema(self):
        """A SQLAlchemy ``+asyncpg`` URL must reach libpq as a bare DSN when no schema is set."""
        from deerflow.runtime.store.async_provider import make_store

        app_config = SimpleNamespace(
            checkpointer=None,
            database=DatabaseConfig(backend="postgres", postgres_url="postgresql+asyncpg://localhost/db"),
        )
        mock_cm = AsyncMock()
        mock_cm.__aenter__.return_value = AsyncMock()
        mock_cm.__aexit__.return_value = False
        mock_store_cls = MagicMock()
        mock_store_cls.from_conn_string.return_value = mock_cm

        with patch.dict(sys.modules, {"langgraph.store.postgres.aio": MagicMock(AsyncPostgresStore=mock_store_cls)}):
            async with make_store(app_config):
                pass

        mock_store_cls.from_conn_string.assert_called_once_with("postgresql://localhost/db")

    @pytest.mark.anyio
    async def test_async_sqlite_store_uses_unified_database_path(self, tmp_path):
        """Unified database SQLite config must use the shared deerflow.db path."""
        from deerflow.runtime.store.async_provider import make_store
        from deerflow.runtime.store.provider import ensure_sqlite_parent_dir

        db_config = DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path))
        app_config = SimpleNamespace(checkpointer=None, database=db_config)
        mock_store = AsyncMock()
        mock_cm = AsyncMock()
        mock_cm.__aenter__.return_value = mock_store
        mock_cm.__aexit__.return_value = False
        mock_store_cls = MagicMock()
        mock_store_cls.from_conn_string.return_value = mock_cm
        mock_module = MagicMock(AsyncSqliteStore=mock_store_cls)

        with (
            patch.dict(sys.modules, {"langgraph.store.sqlite.aio": mock_module}),
            patch(
                "deerflow.runtime.store.async_provider.asyncio.to_thread",
                new_callable=AsyncMock,
            ) as mock_to_thread,
        ):
            async with make_store(app_config) as store:
                assert store is mock_store

        mock_to_thread.assert_awaited_once()
        called_fn, called_path = mock_to_thread.await_args.args
        assert called_fn is ensure_sqlite_parent_dir
        assert called_path == db_config.checkpointer_sqlite_path
        mock_store_cls.from_conn_string.assert_called_once_with(db_config.checkpointer_sqlite_path)
        mock_store.setup.assert_awaited_once()

    def test_sync_store_context_uses_database_config(self):
        """The one-shot sync Store factory must follow unified database config."""
        from deerflow.runtime.store.provider import store_context

        app_config = SimpleNamespace(
            checkpointer=None,
            database=DatabaseConfig(backend="postgres", postgres_url="postgresql://localhost/db"),
        )
        expected_store = object()
        factory = MagicMock(return_value=nullcontext(expected_store))

        with (
            patch("deerflow.runtime.store.provider.get_app_config", return_value=app_config),
            patch("deerflow.runtime.store.provider._sync_store_cm", factory),
            store_context() as store,
        ):
            assert store is expected_store

        resolved = factory.call_args.args[0]
        assert resolved.type == "postgres"
        assert resolved.connection_string == "postgresql://localhost/db"

    def test_sync_store_strips_driver_suffix_without_schema(self):
        """A SQLAlchemy ``+asyncpg`` URL must reach libpq as a bare DSN when no schema is set."""
        from deerflow.runtime.store.provider import store_context

        app_config = SimpleNamespace(
            checkpointer=None,
            database=DatabaseConfig(backend="postgres", postgres_url="postgresql+asyncpg://localhost/db"),
        )
        mock_store_cls = MagicMock()
        mock_store_cls.from_conn_string.return_value = nullcontext(MagicMock())

        with (
            patch("deerflow.runtime.store.provider.get_app_config", return_value=app_config),
            patch.dict(sys.modules, {"langgraph.store.postgres": MagicMock(PostgresStore=mock_store_cls)}),
            store_context(),
        ):
            pass

        mock_store_cls.from_conn_string.assert_called_once_with("postgresql://localhost/db")

    def test_sync_store_singleton_uses_database_config(self):
        """The cached sync Store factory must resolve database config before locking."""
        app_config = SimpleNamespace(
            checkpointer=None,
            database=DatabaseConfig(backend="postgres", postgres_url="postgresql://localhost/db"),
        )
        expected_store = object()
        factory = MagicMock(return_value=nullcontext(expected_store))

        with (
            patch("deerflow.runtime.store.provider.ensure_config_loaded"),
            patch("deerflow.runtime.store.provider.get_app_config", return_value=app_config),
            patch("deerflow.runtime.store.provider._sync_store_cm", factory),
        ):
            assert get_store() is expected_store

        resolved = factory.call_args.args[0]
        assert resolved.type == "postgres"
        assert resolved.connection_string == "postgresql://localhost/db"

    def test_legacy_checkpointer_config_takes_precedence_for_store(self):
        """Backward-compatible checkpointer config must override database for Store."""
        from deerflow.runtime.store.provider import store_context

        app_config = SimpleNamespace(
            checkpointer=CheckpointerConfig(type="memory"),
            database=DatabaseConfig(backend="postgres", postgres_url="postgresql://localhost/db"),
        )
        expected_store = object()
        factory = MagicMock(return_value=nullcontext(expected_store))

        with (
            patch("deerflow.runtime.store.provider.get_app_config", return_value=app_config),
            patch("deerflow.runtime.store.provider._sync_store_cm", factory),
            store_context() as store,
        ):
            assert store is expected_store

        resolved = factory.call_args.args[0]
        assert resolved.type == "memory"
        assert resolved.connection_string is None

    def test_explicit_memory_database_uses_in_memory_store(self):
        """Explicit memory mode remains an intentional non-persistent Store."""
        from langgraph.store.memory import InMemoryStore

        from deerflow.runtime.store.provider import store_context

        app_config = SimpleNamespace(
            checkpointer=None,
            database=DatabaseConfig(backend="memory"),
        )
        with patch("deerflow.runtime.store.provider.get_app_config", return_value=app_config):
            with store_context() as store:
                assert isinstance(store, InMemoryStore)


# ---------------------------------------------------------------------------
# SQLite URI connection strings
# ---------------------------------------------------------------------------

# LangGraph's SQLite ``from_conn_string`` factories connect without
# ``uri=True``, so SQLite treats a ``file:`` URI as a literal filename.
SQLITE_URIS = [
    "file:rel.db?mode=rwc",
    "file::memory:?cache=shared",
    "file:memdb1?mode=memory&cache=shared",
]


class TestSqliteUriRejection:
    """A ``file:`` URI must fail closed instead of creating a file named after it."""

    @pytest.mark.parametrize("conn_string", SQLITE_URIS)
    def test_resolve_rejects_uri(self, conn_string):
        from deerflow.runtime.store._sqlite_utils import resolve_sqlite_conn_str

        with pytest.raises(ValueError, match="SQLite URI"):
            resolve_sqlite_conn_str(conn_string)

    def test_resolve_keeps_memory_and_resolves_paths(self, tmp_path):
        from deerflow.runtime.store._sqlite_utils import resolve_sqlite_conn_str

        assert resolve_sqlite_conn_str(":memory:") == ":memory:"
        assert resolve_sqlite_conn_str(str(tmp_path / "cp.db")) == str(tmp_path / "cp.db")

    @pytest.mark.parametrize("conn_string", ["FILE:x.db", "File:x.db"])
    def test_resolve_treats_non_lowercase_file_prefix_as_path(self, conn_string):
        """SQLite only recognizes a lowercase ``file:`` prefix as a URI, even with ``uri=True``."""
        from deerflow.config.paths import resolve_path
        from deerflow.runtime.store._sqlite_utils import resolve_sqlite_conn_str

        assert resolve_sqlite_conn_str(conn_string) == str(resolve_path(conn_string))

    @pytest.mark.parametrize("conn_string", SQLITE_URIS)
    def test_sync_checkpointer_rejects_uri(self, conn_string, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        load_checkpointer_config_from_dict({"type": "sqlite", "connection_string": conn_string})

        with pytest.raises(ValueError, match="SQLite URI"):
            get_checkpointer()

        assert list(tmp_path.iterdir()) == []

    @pytest.mark.parametrize("conn_string", SQLITE_URIS)
    def test_sync_store_rejects_uri(self, conn_string, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        load_checkpointer_config_from_dict({"type": "sqlite", "connection_string": conn_string})

        with pytest.raises(ValueError, match="SQLite URI"):
            get_store()

        assert list(tmp_path.iterdir()) == []

    @pytest.mark.anyio
    @pytest.mark.parametrize("conn_string", SQLITE_URIS)
    async def test_async_checkpointer_rejects_uri(self, conn_string, tmp_path, monkeypatch):
        from deerflow.runtime.checkpointer.async_provider import make_checkpointer

        monkeypatch.chdir(tmp_path)
        app_config = SimpleNamespace(checkpointer=CheckpointerConfig(type="sqlite", connection_string=conn_string), database=None)

        with pytest.raises(ValueError, match="SQLite URI"):
            async with make_checkpointer(app_config):
                pass

        assert list(tmp_path.iterdir()) == []

    @pytest.mark.anyio
    @pytest.mark.parametrize("conn_string", SQLITE_URIS)
    async def test_async_store_rejects_uri(self, conn_string, tmp_path, monkeypatch):
        from deerflow.runtime.store.async_provider import make_store

        monkeypatch.chdir(tmp_path)
        app_config = SimpleNamespace(checkpointer=CheckpointerConfig(type="sqlite", connection_string=conn_string), database=None)

        with pytest.raises(ValueError, match="SQLite URI"):
            async with make_store(app_config):
                pass

        assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------------------
# app_config.py integration
# ---------------------------------------------------------------------------


class TestAppConfigLoadsCheckpointer:
    def test_load_checkpointer_section(self):
        """load_checkpointer_config_from_dict populates the global config."""
        set_checkpointer_config(None)
        load_checkpointer_config_from_dict({"type": "memory"})
        cfg = get_checkpointer_config()
        assert cfg is not None
        assert cfg.type == "memory"


# ---------------------------------------------------------------------------
# DeerFlowClient falls back to config checkpointer
# ---------------------------------------------------------------------------


class TestClientCheckpointerFallback:
    def test_client_uses_config_checkpointer_when_none_provided(self):
        """DeerFlowClient._ensure_agent falls back to get_checkpointer() when checkpointer=None."""
        from langgraph.checkpoint.memory import InMemorySaver

        from deerflow.client import DeerFlowClient

        load_checkpointer_config_from_dict({"type": "memory"})

        captured_kwargs = {}

        def fake_create_agent(**kwargs):
            captured_kwargs.update(kwargs)
            return MagicMock()

        model_mock = MagicMock()
        config_mock = MagicMock()
        config_mock.models = [model_mock]
        config_mock.database.checkpoint_delta.snapshot_frequency = 10
        config_mock.get_model_config.return_value = MagicMock(supports_vision=False)
        config_mock.checkpointer = None

        config_mock.skills.deferred_discovery = False
        config_mock.skills.container_path = "/mnt/skills"
        config_mock.tool_search.enabled = False

        with (
            patch("deerflow.client.get_app_config", return_value=config_mock),
            patch("deerflow.client.create_agent", side_effect=fake_create_agent),
            patch("deerflow.client.create_chat_model", return_value=MagicMock()),
            patch("deerflow.client.build_middlewares", return_value=[]),
            patch("deerflow.client.apply_prompt_template", return_value=""),
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch("deerflow.client.DeerFlowClient._get_tools", return_value=[]),
        ):
            client = DeerFlowClient(checkpointer=None)
            config = client._get_runnable_config("test-thread")
            client._ensure_agent(config)

        assert "checkpointer" in captured_kwargs
        assert isinstance(captured_kwargs["checkpointer"], InMemorySaver)

    def test_client_explicit_checkpointer_takes_precedence(self):
        """An explicitly provided checkpointer is used even when config checkpointer is set."""
        from deerflow.client import DeerFlowClient

        load_checkpointer_config_from_dict({"type": "memory"})

        explicit_cp = MagicMock()
        captured_kwargs = {}

        def fake_create_agent(**kwargs):
            captured_kwargs.update(kwargs)
            return MagicMock()

        model_mock = MagicMock()
        config_mock = MagicMock()
        config_mock.models = [model_mock]
        config_mock.database.checkpoint_delta.snapshot_frequency = 10
        config_mock.get_model_config.return_value = MagicMock(supports_vision=False)
        config_mock.checkpointer = None

        config_mock.skills.deferred_discovery = False
        config_mock.skills.container_path = "/mnt/skills"
        config_mock.tool_search.enabled = False

        with (
            patch("deerflow.client.get_app_config", return_value=config_mock),
            patch("deerflow.client.create_agent", side_effect=fake_create_agent),
            patch("deerflow.client.create_chat_model", return_value=MagicMock()),
            patch("deerflow.client.build_middlewares", return_value=[]),
            patch("deerflow.client.apply_prompt_template", return_value=""),
            patch("deerflow.client.get_enabled_skills_for_config", return_value=[]),
            patch("deerflow.client.DeerFlowClient._get_tools", return_value=[]),
        ):
            client = DeerFlowClient(checkpointer=explicit_cp)
            config = client._get_runnable_config("test-thread")
            client._ensure_agent(config)

        assert captured_kwargs["checkpointer"] is explicit_cp
