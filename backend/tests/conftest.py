"""Test configuration for the backend test suite.

Sets up sys.path and pre-mocks modules that would cause circular import
issues when unit-testing lightweight config/registry code in isolation.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, NonCallableMock

import pytest

# Make 'app' and 'deerflow' importable from any working directory
sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

# Break the circular import chain that exists in production code:
#   deerflow.subagents.__init__
#     -> .executor (SubagentExecutor, SubagentResult)
#       -> deerflow.agents.thread_state
#         -> deerflow.agents.__init__
#           -> lead_agent.agent
#             -> subagent_limit_middleware
#               -> deerflow.subagents.executor  <-- circular!
#
# By injecting a mock for deerflow.subagents.executor *before* any test module
# triggers the import, __init__.py's "from .executor import ..." succeeds
# immediately without running the real executor module.
_executor_mock = MagicMock()
_executor_mock.SubagentExecutor = MagicMock
_executor_mock.SubagentResult = MagicMock
_executor_mock.SubagentStatus = MagicMock
_executor_mock.MAX_CONCURRENT_SUBAGENTS = 3
_executor_mock.get_background_task_result = MagicMock()

sys.modules["deerflow.subagents.executor"] = _executor_mock


@pytest.fixture(autouse=True)
def _defer_terminal_cycle_collection():
    """Keep the Gateway's periodic full ``gc.collect()`` out of unrelated tests.

    It exists to bound a long-lived Gateway's heap. Here it walks every imported
    test module after whichever run finishes ten seconds after the last pass.
    """
    worker = sys.modules.get("deerflow.runtime.runs.worker")
    if worker is not None:
        worker._TERMINAL_CYCLE_COLLECTION_INTERVAL_SECONDS = 86400.0


@pytest.fixture
def run_lease_clock(monkeypatch):
    """Control run and lease timestamps without changing SQLite or PostgreSQL server time."""
    import asyncio
    from datetime import UTC, datetime, timedelta

    from deerflow.persistence.run import model as run_model
    from deerflow.persistence.run import sql as run_sql
    from deerflow.runtime.runs import manager as run_manager
    from deerflow.runtime.runs.store import memory
    from deerflow.utils import time as runtime_time

    class ClockType(type):
        def __instancecheck__(cls, instance):
            return isinstance(instance, datetime)

    # Preserve ordinary datetimes when serializing rows and binding SQL values.
    class Clock(datetime, metaclass=ClockType):
        current = datetime.now(UTC)
        fromisoformat = staticmethod(datetime.fromisoformat)

        @classmethod
        def now(cls, tz=None):
            return cls.current.replace(tzinfo=None) if tz is None else cls.current.astimezone(tz)

        @classmethod
        def track_loop(cls):
            # Opt in only for deadline tests. Real time keeps ticking so a stalled
            # worker still times out, even when the test stops advancing the clock.
            loop = asyncio.get_running_loop()
            real_time = loop.time
            start = cls.current
            monkeypatch.setattr(loop, "time", lambda: real_time() + (cls.current - start).total_seconds())

        @classmethod
        async def advance_past(cls, deadline):
            cls.current = deadline + timedelta(milliseconds=50)
            # Queue behind all timers due at the original deadline.
            elapsed = asyncio.Event()
            asyncio.get_running_loop().call_later(0, elapsed.set)
            await elapsed.wait()

    for module in (run_manager, memory, run_model, run_sql, runtime_time):
        monkeypatch.setattr(module, "datetime", Clock)
    return Clock


@pytest.fixture
def set_launch_db_time(monkeypatch):
    """Advance the database clock for launch leases independently of the poll timestamp."""
    from datetime import timedelta

    from sqlalchemy import literal

    from deerflow.persistence.scheduled_task_runs import sql

    def set_time(now):
        monkeypatch.setattr(sql, "_launch_lease_time", lambda session, *, seconds_from_now=0: literal(now + timedelta(seconds=seconds_from_now)))

    return set_time


@pytest.fixture()
def provisioner_module():
    """Load docker/provisioner/app.py as an importable test module.

    Shared by test_provisioner_kubeconfig and test_provisioner_pvc_volumes so
    that any change to the provisioner entry-point path or module name only
    needs to be updated in one place.
    """
    repo_root = Path(__file__).resolve().parents[2]
    module_path = repo_root / "docker" / "provisioner" / "app.py"
    spec = importlib.util.spec_from_file_location("provisioner_app_test", module_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    previous_module = sys.modules.get(spec.name)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        if previous_module is None:
            sys.modules.pop(spec.name, None)
        else:
            sys.modules[spec.name] = previous_module


@pytest.fixture
def provisioner_kubernetes(monkeypatch, provisioner_module):
    """Exercise the real Kubernetes SDK with an offline HTTP transport."""
    import json
    from urllib.parse import urlsplit

    import urllib3

    configuration = provisioner_module.k8s_client.Configuration()
    configuration.host = "http://kubernetes.test"
    configuration.proxy = None
    with provisioner_module.k8s_client.ApiClient(configuration) as api_client:
        state = SimpleNamespace(module=provisioner_module, api_client=api_client, calls=[], dispatch=None)

        def request(method, url, *, body=None, **kwargs):
            path = urlsplit(url).path
            payload = json.loads(body) if body else None
            state.calls.append((method, path, payload))
            assert state.dispatch is not None
            status, response = state.dispatch(method, path, payload)
            return urllib3.HTTPResponse(
                status=status,
                body=json.dumps(api_client.sanitize_for_serialization(response)).encode(),
                headers={"Content-Type": "application/json"},
            )

        monkeypatch.setattr(api_client.rest_client.pool_manager, "request", request)
        monkeypatch.setattr(provisioner_module, "core_v1", provisioner_module.k8s_client.CoreV1Api(api_client))
        yield state


@pytest.fixture
def isolated_subagent_capacity():
    """Save, reset, and restore process-wide subagent execution capacity state."""
    from deerflow.subagents import capacity as capacity_module

    with capacity_module._state_lock:
        saved = (capacity_module._config, capacity_module._controller, capacity_module._controller_loop)
        capacity_module._config = capacity_module.SubagentRuntimeConfig()
        capacity_module._controller = None
        capacity_module._controller_loop = None
    try:
        yield capacity_module
    finally:
        with capacity_module._state_lock:
            capacity_module._config, capacity_module._controller, capacity_module._controller_loop = saved


@pytest.fixture
def isolated_extensions_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Keep each test's extensions file and last-known-good cache together."""
    from deerflow.config.extensions_config import reset_extensions_config

    path = tmp_path / "extensions_config.json"
    path.write_text("{}", encoding="utf-8", newline="\n")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(path))
    # Restoring the environment alone leaves the last loaded middleware cached.
    reset_extensions_config()
    try:
        yield path
    finally:
        reset_extensions_config()


# ---------------------------------------------------------------------------
# Auto-set user context for every test unless marked no_auto_user
# ---------------------------------------------------------------------------
#
# Repository methods read ``user_id`` from a contextvar by default
# (see ``deerflow.runtime.user_context``). Without this fixture, every
# pre-existing persistence test would raise RuntimeError because the
# contextvar is unset. The fixture sets a default test user on every
# test; tests that explicitly want to verify behaviour *without* a user
# context should mark themselves ``@pytest.mark.no_auto_user``.


@pytest.fixture(autouse=True)
def _reset_sandbox_binding_state():
    """Clear any leaked process-wide sandbox binding or provider singleton after each test.

    Runs after function-scoped ``monkeypatch`` teardown so tests that patch
    ``_default_sandbox_provider`` restore their patch first, then any leftover
    binding or real provider singleton is cleared cleanly.
    """
    try:
        from deerflow.sandbox import sandbox_provider
    except ImportError:
        yield
        return

    try:
        yield
    finally:
        with sandbox_provider._provider_lock:
            provider = sandbox_provider._default_sandbox_provider
            if sandbox_provider._active_binding_token is not None:
                sandbox_provider._active_binding_token.rolled_back = True
            sandbox_provider._default_sandbox_provider = None
            sandbox_provider._default_sandbox_factory_path = None
            sandbox_provider._default_sandbox_provider_binding = None
            sandbox_provider._active_sandbox_binding = None
            sandbox_provider._active_binding_token = None
            sandbox_provider._lifecycle_generation += 1
            sandbox_provider._state_generation += 1
        if provider is not None:
            from deerflow.sandbox.lease import discard_sandbox_lease_manager

            discard_sandbox_lease_manager(provider)
            reset_fn = getattr(provider, "reset", None)
            if callable(reset_fn) and isinstance(provider, sandbox_provider.SandboxProvider) and not isinstance(provider, NonCallableMock) and type(provider).__module__.startswith("deerflow.sandbox.local"):
                try:
                    reset_fn()
                except Exception:
                    pass


@pytest.fixture(autouse=True)
def _reset_sandbox_authz_config_state():
    """Reset the process-global authorization-config flag between tests.

    Several suites exercise the real ``safe_app_config()`` with an
    authorization-enabled config, while config-less suites rely on its no-op
    branch. Reset the flag for every test so collection order and pytest shard
    ordering cannot leak authorization state across modules.
    """
    from deerflow.authz import sandbox_authz

    sandbox_authz._authorization_config_loaded = False
    yield
    sandbox_authz._authorization_config_loaded = False


@pytest.fixture(autouse=True)
def _reset_skill_storage_singleton():
    """Reset the SkillStorage singleton between tests to prevent cross-test contamination."""
    try:
        from deerflow.skills.storage import reset_skill_storage
    except ImportError:
        yield
        return
    reset_skill_storage()
    try:
        yield
    finally:
        reset_skill_storage()


@pytest.fixture(autouse=True)
def _reset_frozen_checkpoint_channel_mode(monkeypatch):
    """Reset the process-global frozen checkpoint channel mode between tests.

    Production treats ``checkpoint_channel_mode`` (and the delta
    ``snapshot_frequency`` frozen alongside it) as restart-required: the
    first client/app freezes it for the process. The test suite builds many
    clients and apps with different modes in one process, so the freeze must
    not leak across tests. Mirrors the per-test ``monkeypatch.setattr``
    resets already used in test_client.py / test_lead_agent_model_resolution.py.
    """
    from deerflow.runtime import checkpoint_mode

    monkeypatch.setattr(checkpoint_mode, "_frozen_checkpoint_channel_mode", None)
    monkeypatch.setattr(checkpoint_mode, "_frozen_checkpoint_snapshot_frequency", None)
    yield


@pytest.fixture(autouse=True)
def _restore_title_config_singleton():
    """Reset ``_title_config`` to its pristine default after every test.

    ``AppConfig.from_file()`` writes the on-disk ``title`` block into the
    module-level singleton (``config/app_config.py`` calls
    ``load_title_config_from_dict``). Any test that loads the real
    ``config.yaml`` therefore leaves the singleton in a state that
    ``test_title_middleware_core_logic.py`` does not expect; that suite
    relies on the pristine ``TitleConfig()`` default (``enabled=True``).
    We restore the default after every test so test files stay
    independent regardless of order.
    """
    try:
        from deerflow.config.title_config import reset_title_config
    except ImportError:
        yield
        return

    try:
        yield
    finally:
        reset_title_config()


@pytest.fixture(autouse=True)
def _isolate_trace_context():
    """Give every test an unbound request trace context.

    Entry points bind a trace id unconditionally, and ``ensure_trace_id()``
    binds one for the remainder of whatever context it is called in. pytest
    runs the whole session in a single context, so without this reset one
    test's trace would leak into the next and quietly satisfy assertions
    about ids the test under exercise never bound.
    """
    from deerflow.trace_context import bind_trace_id, reset_trace_id

    token = bind_trace_id(None)
    try:
        yield
    finally:
        reset_trace_id(token)


@pytest.fixture(autouse=True)
def _auto_user_context(request):
    """Inject a default ``test-user-autouse`` into the contextvar.

    Opt-out via ``@pytest.mark.no_auto_user``. Uses lazy import so that
    tests which don't touch the persistence layer never pay the cost
    of importing runtime.user_context.
    """
    if request.node.get_closest_marker("no_auto_user"):
        yield
        return

    try:
        from deerflow.runtime.user_context import (
            reset_current_user,
            set_current_user,
        )
    except ImportError:
        yield
        return

    user = SimpleNamespace(id="test-user-autouse", email="test@local")
    token = set_current_user(user)
    try:
        yield
    finally:
        reset_current_user(token)


@pytest.fixture
def batch_sandbox_skills_mount(request):
    return getattr(request, "param", None)


@pytest.fixture
def local_batch_sandbox(monkeypatch, tmp_path, batch_sandbox_skills_mount):
    from deerflow.config.app_config import AppConfig
    from deerflow.config.paths import Paths
    from deerflow.sandbox import sandbox_provider
    from deerflow.sandbox.local import LocalSandboxProvider

    paths = Paths(tmp_path / "sandbox-home")
    paths.ensure_thread_dirs("thread-1", user_id="user-1")
    monkeypatch.setattr("deerflow.config.paths._paths", paths)
    skills_path = tmp_path / "skills"
    skills = {"path": str(skills_path)}
    if batch_sandbox_skills_mount is not None:
        skills["container_path"] = batch_sandbox_skills_mount
        skill = skills_path / "public" / "example"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_bytes(b"---\nname: example\ndescription: Example skill\n---\n")
        (skill / "papers.jsonl").write_bytes(b'{"paper_id":"projected"}')
    config = AppConfig(sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider"}, skills=skills)
    # The local provider and the sandbox authorization gate both read this loader.
    monkeypatch.setattr("deerflow.config.get_app_config", lambda: config)
    sandbox_provider.set_sandbox_provider(LocalSandboxProvider())
    try:
        yield paths
    finally:
        sandbox_provider.shutdown_sandbox_provider()


@pytest.fixture
def load_document_converter():
    """Install one extension document converter as the process's loaded extensions."""
    from deerflow_extension_api import DocumentConverterRegistry, require_capability

    from deerflow.extensions import ExtensionRegistry, reset_loaded_extensions, set_loaded_extensions

    def load(convert, suffixes=(".hwp",), name="demo") -> None:
        registry = ExtensionRegistry()
        with registry.attributed_to("ext-a"):
            require_capability(registry, DocumentConverterRegistry).document_converter(name, suffixes, convert)
        set_loaded_extensions(registry.build())

    yield load
    reset_loaded_extensions()


@pytest.fixture
def load_memory_backend():
    """Install one extension memory backend as the process's loaded extensions."""
    from deerflow_extension_api import MemoryBackendRegistry, require_capability

    from deerflow.agents.memory import reset_memory_manager
    from deerflow.extensions import ExtensionRegistry, reset_loaded_extensions, set_loaded_extensions

    reset_memory_manager()

    def load(manager_class, *, name="custom_mem", factory=None, source="ext-mem:install"):
        registry = ExtensionRegistry()
        with registry.attributed_to(source):
            require_capability(registry, MemoryBackendRegistry).memory_backend(name, manager_class, factory=factory)
        built = registry.build()
        set_loaded_extensions(built)
        reset_memory_manager()
        return built

    yield load
    reset_memory_manager()
    reset_loaded_extensions()


@pytest.fixture
def remote(tmp_path):
    """A POSIX file transport standing in for a remote snapshot sandbox.

    Shared by the snapshot protocol suite and the extension agent-run suite,
    so it lives here instead of either module importing the other's fixtures
    (which breaks collection under --import-mode=importlib).
    """
    import subprocess

    root = tmp_path / "remote"
    root.mkdir()

    def command(script, **kwargs):
        # The transport is replaced, not the script executed in the sandbox.
        result = subprocess.run(script.replace("python3 ", sys.executable + " ", 1), shell=True, capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stderr
        return result.stdout

    return SimpleNamespace(artifact_root=str(root), execute_command=command)


@pytest.fixture(scope="session")
def ci_pytest_markers() -> dict[str, str]:
    """Check the expanded selectors, including targets that share Make variables."""
    import shlex
    import shutil
    import subprocess

    if not shutil.which("make"):
        pytest.skip("checking expanded test targets requires make")
    backend = Path(__file__).resolve().parents[1]
    markers = {}
    for target in ("test-shard", "test-shard-durations", "test-shard-manifest", "test-shard-sample", "test-benchmark", "test-bundled-extensions"):
        output = subprocess.check_output(["make", "-n", target], cwd=backend, text=True)
        (command,) = [line for line in output.splitlines() if "uv run pytest" in line]
        args = shlex.split(command)
        assert args.count("-m") == 1, target
        markers[target] = args[args.index("-m") + 1]
        if target.startswith("test-shard"):
            assert markers[target] == markers["test-shard"], target
    return markers


@pytest.fixture(scope="session")
def ci_marked_modules() -> dict[str, set[str]]:
    """Discover both CI selections in one pass per pytest session."""
    import ast
    import unicodedata

    tests_dir = Path(__file__).resolve().parent
    marked = {"benchmark": set(), "bundled_extension": set()}
    for path in tests_dir.rglob("test_*.py"):
        source = path.read_text(encoding="utf-8")
        # CI can run the checks in separate processes. Skip parsing non-candidates
        # in each one, accounting for Python's NFKC normalization of identifiers.
        if "pytestmark" not in unicodedata.normalize("NFKC", source):
            continue
        for node in ast.parse(source, filename=str(path)).body:
            if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "pytestmark" for target in node.targets):
                # Check only the pytestmark value so marker names in unrelated strings don't count.
                value = ast.dump(node.value)
                for marker, modules in marked.items():
                    if marker in value:
                        modules.add(path.relative_to(tests_dir).as_posix())
    return marked
