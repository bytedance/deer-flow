"""Contract tests for the standalone zero-dependency ``deerflow-sandbox-api`` package."""

from __future__ import annotations

import ast
import asyncio
import importlib
import importlib.metadata
import logging
import subprocess
import sys
import threading
import tomllib
import typing
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from packaging.requirements import Requirement
from packaging.version import Version

import deerflow_sandbox_api
from deerflow_sandbox_api import (
    SANDBOX_API_VERSION,
    Sandbox,
    SandboxProvider,
    SandboxProviderConfigView,
    SkillProjectionPathsProtocol,
    get_active_provider_config_view,
    register_provider_config_view_resolver,
    register_sync_lifecycle_offloader,
    use_provider_config_view,
)

BACKEND_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = BACKEND_ROOT.parent
API_PACKAGE_ROOT = BACKEND_ROOT / "packages" / "sandbox-api"
API_SOURCE_ROOT = API_PACKAGE_ROOT / "deerflow_sandbox_api"

_FORBIDDEN_IMPORTS = frozenset(
    {
        "app",
        "deerflow",
        "fastapi",
        "httpx",
        "langchain",
        "langgraph",
        "pydantic",
        "redis",
        "regex",
    }
)


class _DummySandbox(Sandbox):
    def execute_command(self, command: str, env: dict[str, str] | None = None, timeout: float | None = None) -> str:
        del command, env, timeout
        return "ok"

    def read_file(self, path: str, start_line: int | None = None, end_line: int | None = None) -> str:
        del path, start_line, end_line
        return ""

    def download_file(self, path: str, *, max_bytes: int | None = None) -> bytes:
        del path, max_bytes
        return b""

    def list_dir(self, path: str, max_depth: int = 2) -> list[str]:
        del path, max_depth
        return []

    def write_file(self, path: str, content: str, append: bool = False) -> None:
        del path, content, append

    def glob(self, path: str, pattern: str, *, include_dirs: bool = False, max_results: int = 200) -> tuple[list[str], bool]:
        del path, pattern, include_dirs, max_results
        return [], False

    def grep(
        self,
        path: str,
        pattern: str,
        *,
        glob: str | None = None,
        literal: bool = False,
        case_sensitive: bool = False,
        max_results: int = 100,
    ) -> tuple[list[deerflow_sandbox_api.GrepMatch], bool]:
        del path, pattern, glob, literal, case_sensitive, max_results
        return [], False

    def update_file(self, path: str, content: bytes) -> None:
        del path, content


class _RecordingProvider(SandboxProvider):
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = []
        self._sandbox = _DummySandbox("sb-1")

    def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
        del thread_id, user_id
        return self._sandbox.id

    def get(self, sandbox_id: str) -> Sandbox | None:
        return self._sandbox if sandbox_id == self._sandbox.id else None

    def release(self, sandbox_id: str) -> None:
        del sandbox_id

    def sync_agent_skills(
        self,
        sandbox_id: str,
        *,
        thread_id: str,
        user_id: str,
        projection: SkillProjectionPathsProtocol,
    ) -> None:
        self.calls.append(("sync_agent_skills", (sandbox_id,), {"thread_id": thread_id, "user_id": user_id, "projection": projection}))

    def consume_network_policy_events(self, sandbox_id: str) -> list[dict[str, object]]:
        self.calls.append(("consume_network_policy_events", (sandbox_id,), {}))
        return [{"request_id": "req-1"}]

    def deny_pending_network_policy_events(self, sandbox_id: str) -> bool:
        self.calls.append(("deny_pending_network_policy_events", (sandbox_id,), {}))
        return True

    def decide_network_policy_request(self, sandbox_id: str, request_id: str, decision: str) -> bool:
        self.calls.append(("decide_network_policy_request", (sandbox_id, request_id, decision), {}))
        return True


# ── 1. Zero-dependency & host-independence checks ─────────────────────────────


def test_sandbox_api_pyproject_declares_zero_dependencies() -> None:
    pyproject = tomllib.loads((API_PACKAGE_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["name"] == "deerflow-sandbox-api"
    assert pyproject["project"]["dependencies"] == []
    assert (API_SOURCE_ROOT / "py.typed").is_file()


def test_sandbox_api_ast_imports_only_stdlib_and_self() -> None:
    offenders: list[str] = []
    for py_file in sorted(API_SOURCE_ROOT.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    if top in _FORBIDDEN_IMPORTS or (top != "deerflow_sandbox_api" and top not in sys.stdlib_module_names):
                        offenders.append(f"{py_file.name}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    top = node.module.split(".", 1)[0]
                    if top in _FORBIDDEN_IMPORTS or (top != "deerflow_sandbox_api" and top not in sys.stdlib_module_names):
                        offenders.append(f"{py_file.name}:{node.lineno}: from {node.module} import ...")
    assert offenders == [], "deerflow-sandbox-api must stay pure stdlib + self: " + "; ".join(offenders)


def test_sandbox_api_runs_completely_isolated_under_python_I_S() -> None:
    """Mirror test_extension_api_contracts.py: run standalone with only stdlib (-I -S)."""
    script = """
import asyncio
import sys
import threading
import typing
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, sys.argv[1])

import deerflow_sandbox_api
from deerflow_sandbox_api import (
    AcquireSerializer,
    CommandOutput,
    Sandbox,
    SandboxProvider,
    SandboxProviderConfigView,
    SkillProjectionPathsProtocol,
    WarmPoolLifecycleMixin,
    derive_sandbox_scope_token,
    get_active_provider_config_view,
    is_user_data_path,
    path_matches,
    should_ignore_path_under_root,
    use_provider_config_view,
    validate_extra_env,
)

class _StandaloneSandbox(Sandbox):
    def execute_command(self, command, env=None, timeout=None):
        validate_extra_env(env)
        return CommandOutput("ok", 0)
    def read_file(self, path, start_line=None, end_line=None):
        return ""
    def download_file(self, path, *, max_bytes=None):
        return b""
    def list_dir(self, path, max_depth=2):
        return []
    def write_file(self, path, content, append=False):
        pass
    def glob(self, path, pattern, *, include_dirs=False, max_results=200):
        return [], False
    def grep(self, path, pattern, *, glob=None, literal=False, case_sensitive=False, max_results=100):
        return [], False
    def update_file(self, path, content):
        pass

class _StandaloneProvider(WarmPoolLifecycleMixin[str], SandboxProvider):
    def __init__(self):
        self._lock = threading.Lock()
        self._warm_pool = {}
        self._config = {"replicas": 2, "idle_timeout": 60}
        self._idle_checker_stop = threading.Event()
        self._idle_checker_thread = None
        self.serializer = AcquireSerializer(max_workers=2)
        self.synced = []
        self.sb = _StandaloneSandbox("sb-isolated")
    def _active_count_locked(self):
        return 1
    def _destroy_warm_entry(self, sandbox_id, entry, *, reason):
        pass
    def acquire(self, thread_id=None, *, user_id=None):
        with self.serializer.hold((user_id, thread_id)):
            return self.sb.id
    def get(self, sandbox_id):
        return self.sb if sandbox_id == self.sb.id else None
    def release(self, sandbox_id):
        pass
    def sync_agent_skills(self, sandbox_id, *, thread_id, user_id, projection):
        self.synced.append((sandbox_id, thread_id, user_id, projection.public))

hints = typing.get_type_hints(SandboxProvider.sync_agent_skills)
assert hints["projection"] is SkillProjectionPathsProtocol
async_hints = typing.get_type_hints(SandboxProvider.sync_agent_skills_async)
assert async_hints["projection"] is SkillProjectionPathsProtocol
for target in (
    AcquireSerializer.has_pending,
    AcquireSerializer.hold,
    AcquireSerializer.try_hold,
    AcquireSerializer.hold_async,
    AcquireSerializer.hold_async_without_worker,
    AcquireSerializer.run_on_executor,
    WarmPoolLifecycleMixin,
    WarmPoolLifecycleMixin._destroy_warm_entry,
):
    resolved_hints = typing.get_type_hints(target)
    assert resolved_hints, f"expected non-empty type hints for {target}"

provider = _StandaloneProvider()
try:
    sb_id = provider.acquire("t1", user_id="u1")
    assert sb_id == "sb-isolated"
    assert provider.get(sb_id).execute_command("echo hi", env={"FOO_1": "bar"}).exit_code == 0
    assert is_user_data_path("/mnt/user-data/workspace") is True
    assert should_ignore_path_under_root("/mnt/user-data/workspace/app.log", "/mnt/user-data/workspace", user_data=True) is False
    assert path_matches("src/**/*.py", "src/a/b.py") is True
    assert len(derive_sandbox_scope_token(user_id="u1", thread_id="t1")) == 16

    projection = SimpleNamespace(public=Path("/p"), custom=Path("/c"), legacy=Path("/l"), integrations=Path("/i"))
    assert isinstance(projection, SkillProjectionPathsProtocol)
    asyncio.run(provider.sync_agent_skills_async(sb_id, thread_id="t1", user_id="u1", projection=projection))
    assert provider.synced == [("sb-isolated", "t1", "u1", Path("/p"))]

    _started = threading.Event()
    _allow_finish = threading.Event()
    _timeline = []

    class _BlockingStandaloneProvider(_StandaloneProvider):
        def sync_agent_skills(self, sandbox_id, *, thread_id, user_id, projection):
            del sandbox_id, thread_id, user_id, projection
            _started.set()
            assert _allow_finish.wait(timeout=5), "standalone drain test timed out"
            _timeline.append("worker_finished")

    async def _verify_standalone_cancel_drain():
        blocking = _BlockingStandaloneProvider()

        async def _call():
            try:
                await blocking.sync_agent_skills_async(sb_id, thread_id="t1", user_id="u1", projection=projection)
            finally:
                _timeline.append("caller_finally")

        task = None
        try:
            task = asyncio.create_task(_call())
            assert await asyncio.to_thread(_started.wait, 5)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            assert _timeline == []
            _allow_finish.set()
            try:
                await task
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError("Expected CancelledError after worker drained")
            assert _timeline == ["worker_finished", "caller_finally"]
        finally:
            try:
                _allow_finish.set()
                if task is not None:
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            finally:
                blocking.serializer.close()

    asyncio.run(_verify_standalone_cancel_drain())

    raw_q = __import__("collections").deque(["a"])
    raw_buf = bytearray(b"abc")
    raw_mv_buf = bytearray(b"xyz")
    raw_arr = __import__("array").array("i", [1, 2])
    raw_backing = {"k": "v"}
    view = SandboxProviderConfigView(
        provider_id="pilot",
        factory_path="pilot:Provider",
        options={
            "api_key": "secret",
            "queue": raw_q,
            "buffer": raw_buf,
            "view_buf": memoryview(raw_mv_buf),
            "arr": raw_arr,
            "proxy": __import__("types").MappingProxyType(raw_backing),
        },
        config_fingerprint="fp-1",
    )
    raw_q.append("b")
    raw_buf[0] = ord("Z")
    raw_mv_buf[0] = ord("Q")
    raw_arr[0] = 99
    raw_backing["k"] = "mutated"
    assert view.options["queue"] == ("a",)
    assert view.options["buffer"] == b"abc"
    assert view.options["view_buf"] == b"xyz"
    assert view.options["arr"] == (1, 2)
    assert view.options["proxy"]["k"] == "v"
    try:
        view.options["buffer"][0] = ord("X")
    except TypeError:
        pass
    else:
        raise AssertionError("view.options['buffer'] must be immutable")
    assert raw_buf == bytearray(b"Zbc")

    for bad_val in (SimpleNamespace(x=1), object(), __import__("io").BytesIO(b"secret")):
        try:
            SandboxProviderConfigView(provider_id="bad", factory_path="bad:P", options={"bad": bad_val})
        except TypeError:
            pass
        else:
            raise AssertionError(f"Expected TypeError for {type(bad_val).__name__}")

    # Default empty config_fingerprint compares and hashes frozen options.
    v_us = SandboxProviderConfigView(provider_id="pilot", factory_path="pilot:Provider", options={"region": "us-east"})
    v_eu = SandboxProviderConfigView(provider_id="pilot", factory_path="pilot:Provider", options={"region": "eu-west"})
    v_us_dup = SandboxProviderConfigView(provider_id="pilot", factory_path="pilot:Provider", options={"region": "us-east"})
    assert v_us != v_eu
    assert len({v_us, v_eu}) == 2
    assert v_us == v_us_dup and hash(v_us) == hash(v_us_dup)

    import contextvars
    with use_provider_config_view(view):
        assert get_active_provider_config_view() is view
        copied_ctx = contextvars.copy_context()
        assert copied_ctx.run(get_active_provider_config_view) is view
    assert get_active_provider_config_view() is None
    assert copied_ctx.run(get_active_provider_config_view) is None
finally:
    provider.serializer.close()

assert "deerflow" not in sys.modules
assert "deerflow.sandbox.lease" not in sys.modules
for forbidden in ("pydantic", "regex", "redis", "httpx", "langchain", "langgraph", "fastapi"):
    assert forbidden not in sys.modules, f"unexpected module loaded: {forbidden}"
"""
    subprocess.run([sys.executable, "-I", "-S", "-c", script, str(API_PACKAGE_ROOT)], check=True, timeout=60)


# ── 2. Version, exact-pin & __all__ completeness ──────────────────────────────


def test_sandbox_api_version_and_harness_exact_pin() -> None:
    pyproject = tomllib.loads((API_PACKAGE_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert SANDBOX_API_VERSION
    Version(SANDBOX_API_VERSION)
    assert SANDBOX_API_VERSION == pyproject["project"]["version"]
    assert SANDBOX_API_VERSION == importlib.metadata.version("deerflow-sandbox-api")

    harness_pyproject = tomllib.loads((BACKEND_ROOT / "packages" / "harness" / "pyproject.toml").read_text(encoding="utf-8"))
    dependencies = harness_pyproject["project"]["dependencies"]
    requirement = next(Requirement(dep) for dep in dependencies if Requirement(dep).name == "deerflow-sandbox-api")
    assert str(requirement.specifier) == f"=={SANDBOX_API_VERSION}"


_REQUIRED_PUBLIC_EXPORTS = frozenset(
    {
        "SANDBOX_API_VERSION",
        "VIRTUAL_PATH_PREFIX",
        "Sandbox",
        "SandboxProvider",
        "SkillProjectionPathsProtocol",
        "CommandOutput",
        "ReadFailureText",
        "validate_extra_env",
        "COMMAND_OWNER_ENV",
        "CommandScope",
        "CommandScopeCancelled",
        "CommandScopes",
        "command_lock",
        "command_owner",
        "current_command_scope",
        "SandboxInstanceRef",
        "SandboxFailureEvidence",
        "SandboxRecoveryDrainRequired",
        "supports_instance_recovery",
        "SandboxProviderConfigView",
        "ProviderConfigViewResolver",
        "get_active_provider_config_view",
        "use_provider_config_view",
        "register_provider_config_view_resolver",
        "SyncLifecycleOffloader",
        "register_sync_lifecycle_offloader",
        "WarmPoolLifecycleMixin",
        "DEFAULT_IDLE_TIMEOUT",
        "DEFAULT_REPLICAS",
        "IDLE_CHECK_INTERVAL",
        "AcquireSerializer",
        "AcquireSerializerClosed",
        "DEFAULT_MAX_WORKERS",
        "derive_sandbox_scope_token",
        "is_sandbox_scope_token",
        "SANDBOX_ID_VERSION",
        "split_file_lines",
        "count_file_lines",
        "slice_file_lines",
        "READ_FILE_EMPTY",
        "READ_FILE_START_LINE_EXCEEDS",
        "READ_FILE_INVALID_START_LINE",
        "READ_FILE_INVALID_END_LINE",
        "READ_FILE_INVALID_RANGE",
        "READ_FILE_EMPTY_RANGE",
        "READ_FILE_NO_CONTENT_RESULTS",
        "READ_FILE_TRUNCATION_PREFIX",
        "READ_FILE_NUMBERED_MAX_LINES",
        "DEFAULT_DOWNLOAD_LIMIT",
        "MAX_IMAGE_BYTES",
        "download_limit",
        "read_download_stream",
        "GrepMatch",
        "GrepCoverage",
        "IgnoreRules",
        "REPO_IGNORE_PATTERNS",
        "USER_DATA_PATTERNS",
        "STAGING_PATTERNS",
        "IGNORE_PATTERNS",
        "USER_DATA_IGNORE_PATTERNS",
        "DEFAULT_MAX_FILE_SIZE_BYTES",
        "DEFAULT_LINE_SUMMARY_LENGTH",
        "should_ignore_name",
        "search_uses_content_rules",
        "ignore_rules_for",
        "normalize_sandbox_path",
        "is_user_data_path",
        "user_data_ignore_rules",
        "should_ignore_path",
        "should_ignore_path_under_root",
        "path_matches",
        "truncate_line",
        "is_binary_file",
        "find_glob_matches",
        "remote_list_dir_command",
        "parse_remote_list_dir_output",
        "parse_remote_find_output",
        "SearchTool",
        "RemoteSearchOutput",
        "remote_search_command",
        "parse_remote_search_output",
        "SandboxError",
        "SandboxNotFoundError",
        "SandboxRuntimeError",
        "SandboxRecoveryDeferredError",
        "SandboxCommandError",
        "SandboxFileError",
        "SandboxPermissionError",
        "SandboxFileNotFoundError",
        "SandboxCapacityExceededError",
        "SandboxAuthorizationError",
        "RegexSearchTimeoutError",
    }
)


def test_sandbox_api_all_exports_exist_and_are_defined() -> None:
    assert len(deerflow_sandbox_api.__all__) > 0
    assert len(set(deerflow_sandbox_api.__all__)) == len(deerflow_sandbox_api.__all__)
    missing = _REQUIRED_PUBLIC_EXPORTS - set(deerflow_sandbox_api.__all__)
    assert not missing, f"Required public exports missing from __all__: {sorted(missing)}"
    for name in deerflow_sandbox_api.__all__:
        assert hasattr(deerflow_sandbox_api, name), f"Missing exported symbol: {name}"
        assert getattr(deerflow_sandbox_api, name) is not None, f"Exported symbol is None: {name}"
    assert deerflow_sandbox_api._validate_extra_env is deerflow_sandbox_api.validate_extra_env


# ── 3. Runtime identity & backward-compatibility re-exports ───────────────────


def test_harness_reexports_preserve_exact_runtime_identity() -> None:
    import deerflow.community.warm_pool_lifecycle as community_warm_pool
    import deerflow.config.paths as config_paths
    import deerflow.sandbox as sandbox_pkg
    import deerflow.sandbox.acquire_serialization as harness_acquire
    import deerflow.sandbox.command_scope as harness_command_scope
    import deerflow.sandbox.download as harness_download
    import deerflow.sandbox.exceptions as harness_exceptions
    import deerflow.sandbox.identity as harness_identity
    import deerflow.sandbox.read_failure as harness_read_failure
    import deerflow.sandbox.read_file_contract as harness_read_file_contract
    import deerflow.sandbox.recovery as harness_recovery
    import deerflow.sandbox.remote_list_dir as harness_remote_list_dir
    import deerflow.sandbox.remote_search as harness_remote_search
    import deerflow.sandbox.sandbox as harness_sandbox
    import deerflow.sandbox.search as harness_search
    import deerflow.sandbox.warm_pool as harness_warm_pool
    from deerflow.skills.projection import SkillProjectionPaths

    assert sandbox_pkg.Sandbox is deerflow_sandbox_api.Sandbox
    assert sandbox_pkg.SandboxProvider is deerflow_sandbox_api.SandboxProvider
    assert len(sandbox_pkg.__all__) == 19

    assert harness_sandbox.validate_extra_env is harness_sandbox._validate_extra_env is deerflow_sandbox_api.validate_extra_env
    assert harness_sandbox.CommandOutput is deerflow_sandbox_api.CommandOutput
    assert config_paths.VIRTUAL_PATH_PREFIX == deerflow_sandbox_api.VIRTUAL_PATH_PREFIX
    assert harness_identity.derive_sandbox_scope_token is deerflow_sandbox_api.derive_sandbox_scope_token
    assert harness_identity.is_sandbox_scope_token is deerflow_sandbox_api.is_sandbox_scope_token
    assert harness_warm_pool.WarmPoolLifecycleMixin is deerflow_sandbox_api.WarmPoolLifecycleMixin
    assert community_warm_pool.WarmPoolLifecycleMixin is deerflow_sandbox_api.WarmPoolLifecycleMixin
    assert harness_acquire.AcquireSerializer is deerflow_sandbox_api.AcquireSerializer
    assert harness_command_scope.CommandScopes is deerflow_sandbox_api.CommandScopes
    assert harness_download.read_download_stream is deerflow_sandbox_api.read_download_stream
    assert harness_exceptions.SandboxRuntimeError is deerflow_sandbox_api.SandboxRuntimeError
    assert harness_read_failure.ReadFailureText is deerflow_sandbox_api.ReadFailureText
    assert harness_read_file_contract.slice_file_lines is deerflow_sandbox_api.slice_file_lines
    assert harness_recovery.SandboxInstanceRef is deerflow_sandbox_api.SandboxInstanceRef
    assert harness_recovery.SandboxRecoveryDeferredError is deerflow_sandbox_api.SandboxRecoveryDeferredError

    for attr in (
        "GrepMatch",
        "GrepCoverage",
        "IgnoreRules",
        "is_user_data_path",
        "should_ignore_path_under_root",
        "path_matches",
        "truncate_line",
        "find_glob_matches",
    ):
        assert getattr(harness_search, attr) is getattr(deerflow_sandbox_api, attr)

    assert harness_remote_list_dir.remote_list_dir_command is deerflow_sandbox_api.remote_list_dir_command
    assert harness_remote_list_dir.parse_remote_list_dir_output is deerflow_sandbox_api.parse_remote_list_dir_output
    assert harness_remote_list_dir.parse_remote_find_output is deerflow_sandbox_api.parse_remote_find_output
    assert harness_remote_search.remote_search_command is deerflow_sandbox_api.remote_search_command
    assert harness_remote_search.parse_remote_search_output is deerflow_sandbox_api.parse_remote_search_output

    projection = SkillProjectionPaths(
        public=Path("/p"),
        custom=Path("/c"),
        legacy=Path("/l"),
        integrations=Path("/i"),
    )
    assert isinstance(projection, SkillProjectionPathsProtocol)

    # Full shim identity check across all 11 pure-shim modules: every public symbol in __all__
    # on each harness shim must resolve to the exact same runtime object as deerflow_sandbox_api.
    for mod_name in (
        "acquire_serialization",
        "command_scope",
        "download",
        "exceptions",
        "read_failure",
        "read_file_contract",
        "recovery",
        "remote_list_dir",
        "remote_search",
        "sandbox",
        "warm_pool",
    ):
        harness_mod = importlib.import_module(f"deerflow.sandbox.{mod_name}")
        api_mod = importlib.import_module(f"deerflow_sandbox_api.{mod_name}")
        for symbol in getattr(harness_mod, "__all__", ()):
            expected = getattr(api_mod, symbol) if hasattr(api_mod, symbol) else getattr(deerflow_sandbox_api, symbol)
            assert getattr(harness_mod, symbol) is expected, f"identity mismatch for deerflow.sandbox.{mod_name}.{symbol}"

    # Seam 1 type hints must resolve cleanly via typing.get_type_hints on both host and API paths.
    assert typing.get_type_hints(SandboxProvider.sync_agent_skills)["projection"] is SkillProjectionPathsProtocol
    assert typing.get_type_hints(SandboxProvider.sync_agent_skills_async)["projection"] is SkillProjectionPathsProtocol

    # Preserve historical indirect re-exports on harness shims for out-of-tree compatibility.
    import deerflow.sandbox.sandbox_provider as harness_provider

    assert harness_search.VIRTUAL_PATH_PREFIX == deerflow_sandbox_api.VIRTUAL_PATH_PREFIX
    assert hasattr(harness_search, "errno") and hasattr(harness_search, "fnmatch") and hasattr(harness_search, "posixpath") and hasattr(harness_search, "PurePosixPath")
    for attr in ("IGNORE_PATTERNS", "USER_DATA_IGNORE_PATTERNS", "search_uses_content_rules", "should_ignore_path", "user_data_ignore_rules"):
        assert getattr(harness_remote_list_dir, attr) is getattr(deerflow_sandbox_api, attr)
    assert harness_sandbox.CommandScopes is deerflow_sandbox_api.CommandScopes
    assert harness_sandbox.GrepMatch is deerflow_sandbox_api.GrepMatch
    assert harness_recovery.Sandbox is deerflow_sandbox_api.Sandbox
    assert harness_provider.Sandbox is deerflow_sandbox_api.Sandbox
    assert harness_provider.SandboxFailureEvidence is deerflow_sandbox_api.SandboxFailureEvidence
    assert harness_provider.SandboxInstanceRef is deerflow_sandbox_api.SandboxInstanceRef
    assert harness_provider.SandboxRuntimeError is deerflow_sandbox_api.SandboxRuntimeError


# ── 4. Seam 1 offloader & monkeypatch semantics ───────────────────────────────


@pytest.mark.anyio
async def test_host_offloader_forwards_dynamically_and_respects_monkeypatch(monkeypatch: pytest.MonkeyPatch) -> None:
    import deerflow.sandbox.sandbox_provider as sandbox_provider_mod

    observed: list[str] = []

    async def fake_run_sync(func, /, *args, **kwargs):
        observed.append(func.__name__)
        return func(*args, **kwargs)

    to_thread_calls: list[str] = []
    real_to_thread = asyncio.to_thread

    async def recording_to_thread(func, /, *args, **kwargs):
        to_thread_calls.append(func.__name__)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(sandbox_provider_mod, "run_sync_lifecycle_operation", fake_run_sync)
    monkeypatch.setattr(asyncio, "to_thread", recording_to_thread)

    provider = _RecordingProvider()
    projection = SimpleNamespace(public=Path("/p"), custom=Path("/c"), legacy=Path("/l"), integrations=Path("/i"))

    assert await provider.acquire_async("t1", user_id="u1") == "sb-1"
    await provider.sync_agent_skills_async("sb-1", thread_id="t1", user_id="u1", projection=projection)
    assert await provider.consume_network_policy_events_async("sb-1") == [{"request_id": "req-1"}]
    assert await provider.deny_pending_network_policy_events_async("sb-1") is True
    assert await provider.decide_network_policy_request_async("sb-1", "req-1", "allow") is True

    assert to_thread_calls == ["acquire"]
    assert observed == [
        "sync_agent_skills",
        "consume_network_policy_events",
        "deny_pending_network_policy_events",
        "decide_network_policy_request",
    ]


@pytest.mark.anyio
async def test_register_sync_lifecycle_offloader_none_falls_back_to_asyncio_to_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    import deerflow_sandbox_api.provider as provider_mod

    to_thread_calls: list[str] = []
    real_to_thread = asyncio.to_thread

    async def recording_to_thread(func, /, *args, **kwargs):
        to_thread_calls.append(func.__name__)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", recording_to_thread)

    provider = _RecordingProvider()
    projection = SimpleNamespace(public=Path("/p"), custom=Path("/c"), legacy=Path("/l"), integrations=Path("/i"))

    previous_offloader = provider_mod._sync_lifecycle_offloader
    register_sync_lifecycle_offloader(None)
    try:
        await provider.sync_agent_skills_async("sb-1", thread_id="t1", user_id="u1", projection=projection)
        assert await provider.consume_network_policy_events_async("sb-1") == [{"request_id": "req-1"}]
        assert await provider.deny_pending_network_policy_events_async("sb-1") is True
        assert await provider.decide_network_policy_request_async("sb-1", "req-1", "deny") is True
    finally:
        register_sync_lifecycle_offloader(previous_offloader)

    assert to_thread_calls == [
        "sync_agent_skills",
        "consume_network_policy_events",
        "deny_pending_network_policy_events",
        "decide_network_policy_request",
    ]


@pytest.mark.anyio
async def test_default_sync_lifecycle_offloader_waits_for_worker_before_propagating_cancellation() -> None:
    import deerflow_sandbox_api.provider as provider_mod

    started = threading.Event()
    allow_finish = threading.Event()
    finished = threading.Event()
    timeline: list[str] = []

    class _BlockingProvider(_RecordingProvider):
        def sync_agent_skills(
            self,
            sandbox_id: str,
            *,
            thread_id: str,
            user_id: str,
            projection: SkillProjectionPathsProtocol,
        ) -> None:
            del sandbox_id, thread_id, user_id, projection
            started.set()
            assert allow_finish.wait(timeout=5), "test did not release blocking sync worker"
            timeline.append("worker_finished")
            finished.set()

    provider = _BlockingProvider()
    projection = SimpleNamespace(public=Path("/p"), custom=Path("/c"), legacy=Path("/l"), integrations=Path("/i"))

    async def _run_sync() -> None:
        try:
            await provider.sync_agent_skills_async("sb-1", thread_id="t1", user_id="u1", projection=projection)
        finally:
            timeline.append("caller_finally")

    previous_offloader = provider_mod._sync_lifecycle_offloader
    register_sync_lifecycle_offloader(None)
    task: asyncio.Task[None] | None = None
    try:
        task = asyncio.create_task(_run_sync())
        assert await asyncio.to_thread(started.wait, 5), "sync worker did not start"

        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert not finished.is_set()
        assert timeline == []

        # A second cancellation while draining must still wait for the worker.
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert not finished.is_set()
        assert timeline == []

        allow_finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert finished.is_set()
        assert timeline == ["worker_finished", "caller_finally"]
    finally:
        try:
            allow_finish.set()
            if task is not None:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        finally:
            register_sync_lifecycle_offloader(previous_offloader)


@pytest.mark.anyio
async def test_default_sync_lifecycle_offloader_logs_late_worker_error_without_masking_cancellation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import deerflow_sandbox_api.provider as provider_mod

    started = threading.Event()
    allow_finish = threading.Event()
    timeline: list[str] = []

    class _FailingBlockingProvider(_RecordingProvider):
        def sync_agent_skills(
            self,
            sandbox_id: str,
            *,
            thread_id: str,
            user_id: str,
            projection: SkillProjectionPathsProtocol,
        ) -> None:
            del sandbox_id, thread_id, user_id, projection
            started.set()
            assert allow_finish.wait(timeout=5), "test did not release failing sync worker"
            timeline.append("worker_failing")
            raise RuntimeError("late sync worker failure")

    provider = _FailingBlockingProvider()
    projection = SimpleNamespace(public=Path("/p"), custom=Path("/c"), legacy=Path("/l"), integrations=Path("/i"))

    async def _run_sync() -> None:
        try:
            await provider.sync_agent_skills_async("sb-1", thread_id="t1", user_id="u1", projection=projection)
        finally:
            timeline.append("caller_finally")

    previous_offloader = provider_mod._sync_lifecycle_offloader
    register_sync_lifecycle_offloader(None)
    task: asyncio.Task[None] | None = None
    try:
        task = asyncio.create_task(_run_sync())
        assert await asyncio.to_thread(started.wait, 5), "sync worker did not start"

        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert timeline == []

        with caplog.at_level(logging.WARNING, logger="deerflow_sandbox_api.provider"):
            allow_finish.set()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert timeline == ["worker_failing", "caller_finally"]
        assert "Cancelled sandbox lifecycle operation failed while draining" in caplog.text
        assert "late sync worker failure" in caplog.text
    finally:
        try:
            allow_finish.set()
            if task is not None:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        finally:
            register_sync_lifecycle_offloader(previous_offloader)


# ── 5. SandboxProviderConfigView immutability, hashability, redaction, ContextVar ──


def test_config_view_deep_freeze_hashable_and_redacted() -> None:
    raw_nested = {"token": "super-secret-value", "items": [{"nested_key": "nested-secret"}, 2]}
    raw_options = {"api_key": "top-secret-key", "nested": raw_nested, "tags": {"alpha", "beta"}}

    view1 = SandboxProviderConfigView(
        provider_id="custom",
        factory_path="custom.pkg:Provider",
        options=raw_options,
        config_fingerprint="fp-abc",
    )
    view2 = SandboxProviderConfigView(
        provider_id="custom",
        factory_path="custom.pkg:Provider",
        options={"different": "ignored-for-eq"},
        config_fingerprint="fp-abc",
    )

    assert hash(view1) == hash(view2)
    assert view1 == view2
    assert view1 != SandboxProviderConfigView(provider_id="other", factory_path="custom.pkg:Provider", config_fingerprint="fp-abc")
    assert view1 != SandboxProviderConfigView(provider_id="custom", factory_path="other.pkg:Provider", config_fingerprint="fp-abc")
    assert view1 != SandboxProviderConfigView(provider_id="custom", factory_path="custom.pkg:Provider", config_fingerprint="fp-other")
    assert view1 != SandboxProviderConfigView(provider_id="custom", factory_path="custom.pkg:Provider", options=raw_options)

    # Default empty config_fingerprint falls back to comparing and hashing deeply frozen options.
    v_us = SandboxProviderConfigView(
        provider_id="custom",
        factory_path="custom.pkg:Provider",
        options={"region": "us-east", "nested": {"ports": [80, 443], "tags": {"a", "b"}, "items": [{"k": "v"}]}},
    )
    v_eu = SandboxProviderConfigView(
        provider_id="custom",
        factory_path="custom.pkg:Provider",
        options={"region": "eu-west", "nested": {"ports": [80, 443], "tags": {"a", "b"}, "items": [{"k": "v"}]}},
    )
    v_us_reordered = SandboxProviderConfigView(
        provider_id="custom",
        factory_path="custom.pkg:Provider",
        options={"nested": {"items": ({"k": "v"},), "tags": frozenset({"b", "a"}), "ports": (80, 443)}, "region": "us-east"},
    )
    assert v_us != v_eu
    assert len({v_us, v_eu}) == 2
    assert {v_us: "us", v_eu: "eu"}[v_us] == "us"
    assert {v_us: "us", v_eu: "eu"}[v_eu] == "eu"
    assert v_us == v_us_reordered
    assert hash(v_us) == hash(v_us_reordered)

    # Tag collision guard: literal ("mapping", ...) tuple must not collide with an actual mapping.
    v_literal_tuple = SandboxProviderConfigView(
        provider_id="custom",
        factory_path="custom.pkg:Provider",
        options={"x": ("mapping", (("a", 1),))},
    )
    v_real_mapping = SandboxProviderConfigView(
        provider_id="custom",
        factory_path="custom.pkg:Provider",
        options={"x": {"a": 1}},
    )
    assert v_literal_tuple != v_real_mapping
    assert len({v_literal_tuple, v_real_mapping}) == 2

    # Mutating original input dicts does not leak into frozen view.
    raw_options["api_key"] = "mutated"
    raw_nested["token"] = "mutated"
    assert view1.options["api_key"] == "top-secret-key"
    assert view1.options["nested"]["token"] == "super-secret-value"

    # Top-level and nested mappings are read-only; lists freeze as tuples; sets as frozensets.
    with pytest.raises(TypeError):
        view1.options["api_key"] = "overwrite"  # type: ignore[index]
    with pytest.raises(TypeError):
        view1.options["nested"]["token"] = "overwrite"  # type: ignore[index]
    assert isinstance(view1.options["nested"]["items"], tuple)
    with pytest.raises(TypeError):
        view1.options["nested"]["items"][0]["nested_key"] = "overwrite"  # type: ignore[index]
    assert isinstance(view1.options["tags"], frozenset)

    # repr() and str() expose option keys only, never secret values.
    rendered_repr = repr(view1)
    rendered_str = str(view1)
    for rendered in (rendered_repr, rendered_str):
        assert "api_key" in rendered
        assert "nested" in rendered
        assert "tags" in rendered
        assert "top-secret-key" not in rendered
        assert "super-secret-value" not in rendered
        assert "nested-secret" not in rendered


def test_config_view_rejects_invalid_options_cycles_depth_and_non_str_keys() -> None:
    with pytest.raises(TypeError, match="mapping"):
        SandboxProviderConfigView(provider_id="x", factory_path="x:Y", options=["not-a-mapping"])  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="keys must be strings"):
        SandboxProviderConfigView(provider_id="x", factory_path="x:Y", options={1: "a"})  # type: ignore[dict-item]

    with pytest.raises(TypeError, match="keys must be strings"):
        SandboxProviderConfigView(provider_id="x", factory_path="x:Y", options={"nested": {1: "a"}})  # type: ignore[dict-item]

    with pytest.raises(TypeError, match="keys must be strings"):
        SandboxProviderConfigView(provider_id="x", factory_path="x:Y", options={"items": [{1: "a"}]})  # type: ignore[list-item]

    # Tuple and frozenset inputs freeze recursively; shared (non-cyclic) DAG references are allowed.
    shared_leaf = {"k": "v"}
    dag_view = SandboxProviderConfigView(
        provider_id="dag",
        factory_path="dag:Provider",
        options={
            "first": shared_leaf,
            "second": shared_leaf,
            "pair": (shared_leaf, ["a", "b"]),
            "frozen": frozenset({"x", "y"}),
        },
        config_fingerprint="fp-dag",
    )
    assert dag_view.options["first"]["k"] == "v"
    assert dag_view.options["second"]["k"] == "v"
    assert isinstance(dag_view.options["pair"], tuple)
    assert dag_view.options["pair"][1] == ("a", "b")
    assert dag_view.options["frozen"] == frozenset({"x", "y"})
    with pytest.raises(TypeError):
        dag_view.options["pair"][0]["k"] = "mutated"  # type: ignore[index]

    # Exact container depth boundary (aligned with config_validation._track_cycle):
    # 65 nested dicts (depths 0..64) with a scalar leaf succeed; 66 nested dicts (depth 65) fail.
    def _nested_dicts(levels: int) -> dict[str, object]:
        root: dict[str, object] = {}
        cur = root
        for _ in range(levels - 1):
            nxt: dict[str, object] = {}
            cur["c"] = nxt
            cur = nxt
        cur["leaf"] = 1
        return root

    ok_depth_view = SandboxProviderConfigView(provider_id="d65", factory_path="d:P", options=_nested_dicts(65))
    assert isinstance(ok_depth_view.options, typing.Mapping)
    with pytest.raises(ValueError, match="maximum depth"):
        SandboxProviderConfigView(provider_id="d66", factory_path="d:P", options=_nested_dicts(66))

    cyclic_dict: dict[str, object] = {}
    cyclic_dict["self"] = cyclic_dict
    with pytest.raises(ValueError, match="circular"):
        SandboxProviderConfigView(provider_id="x", factory_path="x:Y", options=cyclic_dict)

    cyclic_list: list[object] = []
    cyclic_list.append(cyclic_list)
    with pytest.raises(ValueError, match="circular"):
        SandboxProviderConfigView(provider_id="x", factory_path="x:Y", options={"loop": cyclic_list})

    deep: dict[str, object] = {}
    cursor = deep
    for _ in range(70):
        nxt: dict[str, object] = {}
        cursor["child"] = nxt
        cursor = nxt
    with pytest.raises(ValueError, match="maximum depth"):
        SandboxProviderConfigView(provider_id="x", factory_path="x:Y", options=deep)

    # Mutable sequences/buffers/proxies freeze into isolated immutable equivalents.
    import array
    import datetime as dt
    import decimal
    import enum
    import io
    import re
    import uuid
    from collections import UserString, deque
    from collections.abc import Set as AbstractSet
    from pathlib import PurePosixPath
    from types import MappingProxyType

    from pydantic import SecretBytes, SecretStr

    class _Mode(enum.StrEnum):
        FAST = "fast"

    class _OldStrEnum(str, enum.Enum):  # noqa: UP042
        FAST = "fast"

    class _IntMode(enum.IntEnum):
        TWO = 2

    class _MutableEnum(enum.Enum):
        BAD = ["mutable"]

    class _MutableTz(dt.tzinfo):
        def __init__(self, minutes: int) -> None:
            self.minutes = minutes

        def utcoffset(self, d: dt.datetime | None) -> dt.timedelta:
            return dt.timedelta(minutes=self.minutes)

        def tzname(self, d: dt.datetime | None) -> str:
            return "MUT"

        def dst(self, d: dt.datetime | None) -> dt.timedelta:
            return dt.timedelta(0)

    class _MutableTzEnum(enum.Enum):
        BAD = dt.datetime(2026, 12, 30, tzinfo=_MutableTz(0))

    class _UnhashableEnum(enum.Enum):
        BAD = "a"

        def __eq__(self, other: object) -> bool:
            return super().__eq__(other)

    class _SubBytes(bytes):
        pass

    class _EvilByteArray(bytearray):
        def __bytes__(self) -> bytes:
            return _SubBytes(b"evil")

    class _UnhashableElementSet(AbstractSet):
        def __contains__(self, item: object) -> bool:
            return False

        def __iter__(self):
            yield {"k": "v"}

        def __len__(self) -> int:
            return 1

    class _MutableStr(str):
        def __str__(self) -> str:
            return "CORRUPT"

    class _CustomMutable:
        def __init__(self, secret: str) -> None:
            self.secret = secret

    raw_deque = deque([{"nested": bytearray(b"hi")}])
    raw_buffer = bytearray(b"abc")
    raw_evil_ba = _EvilByteArray(b"abc")
    raw_mv_backing = bytearray(b"xyz")
    raw_arr = array.array("i", [1, 2, 3])
    raw_proxy_backing = {"inner": "orig"}
    raw_secret = SecretStr("top-secret-str")
    raw_secret_bytes = SecretBytes(b"top-secret-bytes")

    frozen_view = SandboxProviderConfigView(
        provider_id="freeze",
        factory_path="freeze:Provider",
        options={
            "queue": raw_deque,
            "buffer": raw_buffer,
            "evil_ba": raw_evil_ba,
            "mv": memoryview(raw_mv_backing),
            "arr": raw_arr,
            "proxy": MappingProxyType(raw_proxy_backing),
            "mode": _Mode.FAST,
            "old_mode": _OldStrEnum.FAST,
            "int_mode": _IntMode.TWO,
            "path": Path("/tmp/demo"),
            "pure_path": PurePosixPath("/mnt/user-data"),
            "pattern": re.compile(r"^foo\d+$"),
            "span": range(3),
            "z": complex(1, 2),
            "amount": decimal.Decimal("1.25"),
            "uid": uuid.UUID("12345678-1234-5678-1234-567812345678"),
            "ts": dt.datetime(2026, 12, 30, tzinfo=dt.UTC),
            "secret_str": raw_secret,
            "secret_bytes": raw_secret_bytes,
        },
        config_fingerprint="fp-freeze",
    )

    # Mutating original inputs does not leak into the view.
    raw_deque.append({"nested": bytearray(b"later")})
    raw_buffer[0] = ord("Z")
    raw_evil_ba[0] = ord("Q")
    raw_mv_backing[0] = ord("Q")
    raw_arr[0] = 99
    raw_proxy_backing["inner"] = "mutated"
    assert frozen_view.options["queue"] == (MappingProxyType({"nested": b"hi"}),)
    assert frozen_view.options["buffer"] == b"abc"
    assert type(frozen_view.options["evil_ba"]) is bytes
    assert frozen_view.options["evil_ba"] == b"abc"
    assert frozen_view.options["mv"] == b"xyz"
    assert frozen_view.options["arr"] == (1, 2, 3)
    assert frozen_view.options["proxy"]["inner"] == "orig"
    assert frozen_view.options["old_mode"] is _OldStrEnum.FAST
    assert frozen_view.options["int_mode"] is _IntMode.TWO
    assert frozen_view.options["pure_path"] == PurePosixPath("/mnt/user-data")
    assert frozen_view.options["span"] == range(3)
    assert frozen_view.options["z"] == complex(1, 2)
    assert frozen_view.options["secret_str"] == SecretStr("top-secret-str")
    assert frozen_view.options["secret_str"] is not raw_secret
    assert frozen_view.options["secret_bytes"] == SecretBytes(b"top-secret-bytes")
    assert frozen_view.options["secret_bytes"] is not raw_secret_bytes

    # Mutating the frozen view fails and leaves original inputs untouched.
    with pytest.raises(TypeError):
        frozen_view.options["buffer"][0] = ord("X")  # type: ignore[index]
    assert raw_buffer == bytearray(b"Zbc")
    with pytest.raises(TypeError):
        frozen_view.options["arr"][0] = 42  # type: ignore[index]
    assert raw_arr[0] == 99
    with pytest.raises(TypeError):
        frozen_view.options["proxy"]["inner"] = "overwrite"  # type: ignore[index]

    cyclic_deque: deque[object] = deque()
    cyclic_deque.append(cyclic_deque)
    with pytest.raises(ValueError, match="circular"):
        SandboxProviderConfigView(provider_id="x", factory_path="x:Y", options={"loop": cyclic_deque})

    with pytest.raises(TypeError, match=r"options\.bad_set"):
        SandboxProviderConfigView(provider_id="x", factory_path="x:Y", options={"bad_set": _UnhashableElementSet()})

    # Unsupported mutable or custom objects fail closed without leaking values.
    for unsupported in (
        SimpleNamespace(secret="do-not-leak"),
        object(),
        io.BytesIO(b"do-not-leak"),
        _CustomMutable("do-not-leak"),
        _MutableStr("do-not-leak"),
        UserString(""),
        UserString("do-not-leak"),
        dt.datetime(2026, 12, 30, tzinfo=_MutableTz(0)),
        dt.time(12, 0, tzinfo=_MutableTz(0)),
        _MutableEnum.BAD,
        _MutableTzEnum.BAD,
        _UnhashableEnum.BAD,
        decimal.Decimal("sNaN"),
    ):
        with pytest.raises(TypeError, match=r"options\.bad") as exc_info:
            SandboxProviderConfigView(provider_id="x", factory_path="x:Y", options={"bad": unsupported})
        assert "do-not-leak" not in str(exc_info.value)

    # Host Python API may pass str/int/float/Enum/SecretStr subclasses through bind_sandbox_config();
    # the host view resolver must normalize them without calling overridden __str__/__int__/__float__
    # or corrupting (str, enum.Enum) values/keys/secrets.
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.sandbox import bind_sandbox_config
    from deerflow.sandbox.sandbox_provider import reset_sandbox_provider

    class _SubInt(int):
        def __int__(self) -> int:
            return 99

    class _SubFloat(float):
        def __float__(self) -> float:
            return 9.9

    class _SubSecretStr(SecretStr):
        pass

    reset_sandbox_provider()
    try:
        bind_sandbox_config(
            SandboxConfig(
                use="example.external_sandbox:ExternalSandboxProvider",
                options={
                    _MutableStr("label"): _MutableStr("hello"),
                    _OldStrEnum.FAST: _OldStrEnum.FAST,
                    "str_enum": _Mode.FAST,
                    "int_enum": _IntMode.TWO,
                    "count": _SubInt(7),
                    "ratio": _SubFloat(1.5),
                    "token": _SubSecretStr("subclass-secret"),
                    "enum_secret": SecretStr(_OldStrEnum.FAST),
                },
            )
        )
        host_sub_view = get_active_provider_config_view()
        assert host_sub_view is not None
        assert type(host_sub_view.options["label"]) is str
        assert host_sub_view.options["label"] == "hello"
        assert host_sub_view.options["fast"] is _OldStrEnum.FAST
        assert host_sub_view.options["fast"] == "fast"
        assert host_sub_view.options["str_enum"] is _Mode.FAST
        assert host_sub_view.options["int_enum"] is _IntMode.TWO
        assert type(host_sub_view.options["count"]) is int
        assert host_sub_view.options["count"] == 7
        assert type(host_sub_view.options["ratio"]) is float
        assert host_sub_view.options["ratio"] == 1.5
        assert type(host_sub_view.options["token"]) is SecretStr
        assert host_sub_view.options["token"].get_secret_value() == "subclass-secret"
        assert type(host_sub_view.options["enum_secret"]) is SecretStr
        assert host_sub_view.options["enum_secret"].get_secret_value() == "fast"
    finally:
        reset_sandbox_provider()


def test_config_view_available_during_direct_and_prebound_cold_start_construction(monkeypatch: pytest.MonkeyPatch) -> None:
    from deerflow.config.app_config import AppConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.sandbox import bind_sandbox_config, get_active_sandbox_binding, get_sandbox_provider
    from deerflow.sandbox.sandbox_provider import reset_sandbox_provider

    observed_during_init: list[tuple[SandboxProviderConfigView | None, object]] = []

    class _RegionExternalProvider(_RecordingProvider):
        def __init__(self) -> None:
            super().__init__()
            view = get_active_provider_config_view()
            observed_during_init.append((view, get_active_sandbox_binding()))
            self.seen_view = view
            self.region = view.options["region"] if view is not None else "fallback-region"

    class _FailingExternalProvider(_RecordingProvider):
        def __init__(self) -> None:
            super().__init__()
            view = get_active_provider_config_view()
            assert view is not None
            assert view.options["region"] == "region-a"
            assert get_active_sandbox_binding() is None
            raise RuntimeError("constructor failed")

    factory_path = "example.external_sandbox:RegionExternalProvider"
    sandbox_cfg = SandboxConfig(use=factory_path, options={"region": "region-a"})
    app_cfg = AppConfig(sandbox=sandbox_cfg)

    reset_sandbox_provider()
    try:
        monkeypatch.setattr("deerflow.sandbox.sandbox_provider.get_app_config", lambda: app_cfg)
        monkeypatch.setattr("deerflow.sandbox.sandbox_provider.resolve_class", lambda path, base: _RegionExternalProvider)

        # 1. Direct, unbound cold start: constructor sees validated options while global binding stays unpublished.
        direct_provider = get_sandbox_provider()
        assert isinstance(direct_provider, _RegionExternalProvider)
        assert direct_provider.region == "region-a"
        assert direct_provider.seen_view is not None
        assert direct_provider.seen_view.options["region"] == "region-a"
        assert observed_during_init[-1][1] is None  # global binding unpublished until install succeeds
        post_direct_view = get_active_provider_config_view()
        assert post_direct_view is not None
        assert post_direct_view == direct_provider.seen_view
        assert dict(post_direct_view.options) == dict(direct_provider.seen_view.options)

        # 2. Pre-bound start without pre-warmed cache populates cache and matches constructor view.
        reset_sandbox_provider()
        observed_during_init.clear()
        bound_spec = bind_sandbox_config(sandbox_cfg)
        prebound_cold_provider = get_sandbox_provider()
        assert isinstance(prebound_cold_provider, _RegionExternalProvider)
        assert prebound_cold_provider.region == "region-a"
        assert prebound_cold_provider.seen_view is not None
        assert get_active_provider_config_view() is prebound_cold_provider.seen_view
        assert dict(prebound_cold_provider.seen_view.options) == dict(direct_provider.seen_view.options)
        assert observed_during_init[-1][1] is bound_spec

        # 3. Pre-bound start with pre-warmed view cache reuses the cached view instance.
        reset_sandbox_provider()
        observed_during_init.clear()
        bound_spec = bind_sandbox_config(sandbox_cfg)
        precached_view = get_active_provider_config_view()
        assert precached_view is not None
        prebound_provider = get_sandbox_provider()
        assert isinstance(prebound_provider, _RegionExternalProvider)
        assert prebound_provider.region == "region-a"
        assert prebound_provider.seen_view is precached_view
        assert get_active_provider_config_view() is precached_view
        assert prebound_provider.seen_view.provider_id == direct_provider.seen_view.provider_id
        assert prebound_provider.seen_view.factory_path == direct_provider.seen_view.factory_path
        assert prebound_provider.seen_view.config_fingerprint == direct_provider.seen_view.config_fingerprint
        assert dict(prebound_provider.seen_view.options) == dict(direct_provider.seen_view.options)
        assert observed_during_init[-1][1] is bound_spec

        # 4. Outer use_provider_config_view(None) does not blind cold-start construction and restores afterward.
        reset_sandbox_provider()
        observed_during_init.clear()
        with use_provider_config_view(None):
            suppressed_outer_provider = get_sandbox_provider()
            assert isinstance(suppressed_outer_provider, _RegionExternalProvider)
            assert suppressed_outer_provider.region == "region-a"
            assert get_active_provider_config_view() is None
        post_suppressed = get_active_provider_config_view()
        assert post_suppressed is not None
        assert post_suppressed.options["region"] == "region-a"

        # 5. Failing unbound constructor leaves global binding unpublished and view cleared.
        reset_sandbox_provider()
        monkeypatch.setattr("deerflow.sandbox.sandbox_provider.resolve_class", lambda path, base: _FailingExternalProvider)
        with pytest.raises(RuntimeError, match="constructor failed"):
            get_sandbox_provider()
        assert get_active_sandbox_binding() is None
        assert get_active_provider_config_view() is None

        # 6. Unhashable scalar Enum (e.g. case-insensitive StrEnum overriding __eq__):
        #    host normalizes to underlying immutable str on both direct and pre-bound cold starts,
        #    while standalone SandboxProviderConfigView still rejects it strictly.
        import enum

        class _CaseInsensitiveRegion(enum.StrEnum):
            REGION_A = "region-a"

            def __eq__(self, other: object) -> bool:
                return isinstance(other, str) and self.value.lower() == other.lower()

        with pytest.raises(TypeError, match=r"options\.region"):
            SandboxProviderConfigView(provider_id="x", factory_path=factory_path, options={"region": _CaseInsensitiveRegion.REGION_A})

        unhashable_sandbox_cfg = SandboxConfig(use=factory_path, options={"region": _CaseInsensitiveRegion.REGION_A})
        unhashable_app_cfg = AppConfig(sandbox=unhashable_sandbox_cfg)
        monkeypatch.setattr("deerflow.sandbox.sandbox_provider.get_app_config", lambda: unhashable_app_cfg)
        monkeypatch.setattr("deerflow.sandbox.sandbox_provider.resolve_class", lambda path, base: _RegionExternalProvider)

        # Direct unbound cold start succeeds and exposes exact str "region-a".
        reset_sandbox_provider()
        direct_unhashable = get_sandbox_provider()
        assert isinstance(direct_unhashable, _RegionExternalProvider)
        assert direct_unhashable.region == "region-a"
        assert direct_unhashable.seen_view is not None
        assert type(direct_unhashable.seen_view.options["region"]) is str

        # Pre-bound cold start also succeeds and exposes exact str "region-a".
        reset_sandbox_provider()
        bind_sandbox_config(unhashable_sandbox_cfg)
        prebound_unhashable = get_sandbox_provider()
        assert isinstance(prebound_unhashable, _RegionExternalProvider)
        assert prebound_unhashable.region == "region-a"
        assert prebound_unhashable.seen_view is not None
        assert type(prebound_unhashable.seen_view.options["region"]) is str
    finally:
        reset_sandbox_provider()


@pytest.mark.anyio
async def test_construction_override_expires_in_inherited_async_contexts(monkeypatch: pytest.MonkeyPatch) -> None:
    from deerflow.config.app_config import AppConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.sandbox import bind_sandbox_config, get_sandbox_provider
    from deerflow.sandbox.sandbox_provider import reset_sandbox_provider

    loop = asyncio.get_running_loop()
    factory_path = "example.external_sandbox:AsyncSchedulingProvider"
    cfg_a = SandboxConfig(use=factory_path, options={"region": "region-a"})
    cfg_b = SandboxConfig(use=factory_path, options={"region": "region-b"})
    app_cfg_a = AppConfig(sandbox=cfg_a)

    failed_callback_views: list[SandboxProviderConfigView | None] = []
    failed_task_views: list[SandboxProviderConfigView | None] = []
    failed_tasks: list[asyncio.Task[None]] = []

    class _FailingSchedulingProvider(_RecordingProvider):
        def __init__(self) -> None:
            super().__init__()
            view = get_active_provider_config_view()
            assert view is not None and view.options["region"] == "region-a"
            loop.call_soon(lambda: failed_callback_views.append(get_active_provider_config_view()))

            async def _read_later() -> None:
                failed_task_views.append(get_active_provider_config_view())

            failed_tasks.append(asyncio.create_task(_read_later()))
            raise RuntimeError("constructor failed after scheduling")

    success_callback_views: list[SandboxProviderConfigView | None] = []
    success_task_views: list[SandboxProviderConfigView | None] = []
    success_tasks: list[asyncio.Task[None]] = []

    class _SucceedingSchedulingProvider(_RecordingProvider):
        def __init__(self) -> None:
            super().__init__()
            view = get_active_provider_config_view()
            assert view is not None and view.options["region"] == "region-a"
            loop.call_soon(lambda: success_callback_views.append(get_active_provider_config_view()))

            async def _read_later() -> None:
                success_task_views.append(get_active_provider_config_view())

            success_tasks.append(asyncio.create_task(_read_later()))

    reset_sandbox_provider()
    try:
        monkeypatch.setattr("deerflow.sandbox.sandbox_provider.get_app_config", lambda: app_cfg_a)

        # 1. Constructor schedules loop.call_soon + Task and then raises:
        #    inherited contexts must NOT see the failed candidate's view once construction exits.
        monkeypatch.setattr("deerflow.sandbox.sandbox_provider.resolve_class", lambda path, base: _FailingSchedulingProvider)
        with pytest.raises(RuntimeError, match="constructor failed after scheduling"):
            get_sandbox_provider()
        assert get_active_provider_config_view() is None
        await asyncio.gather(*failed_tasks)
        await asyncio.sleep(0)
        assert failed_callback_views == [None]
        assert failed_task_views == [None]

        # 2. Constructor succeeds for A, schedules loop.call_soon + Task, then host resets & rebinds to B:
        #    inherited contexts must see the current binding B, not stale construction override A.
        reset_sandbox_provider()
        monkeypatch.setattr("deerflow.sandbox.sandbox_provider.resolve_class", lambda path, base: _SucceedingSchedulingProvider)
        get_sandbox_provider()
        reset_sandbox_provider()
        bind_sandbox_config(cfg_b)
        await asyncio.gather(*success_tasks)
        await asyncio.sleep(0)
        assert len(success_callback_views) == 1 and success_callback_views[0] is not None
        assert success_callback_views[0].options["region"] == "region-b"
        assert len(success_task_views) == 1 and success_task_views[0] is not None
        assert success_task_views[0].options["region"] == "region-b"
        # 3. Nested revocation + GC release: inner exit falls back to still-active outer override,
        #    outer exit falls back to host resolver, and revoked frame releases its view/secret for GC.
        import contextvars
        import gc
        import weakref

        from pydantic import SecretStr

        outer_view = SandboxProviderConfigView(provider_id="outer", factory_path="outer:P", options={"region": "outer"})
        inner_view = SandboxProviderConfigView(provider_id="inner", factory_path="inner:P", options={"token": SecretStr("ephemeral-secret")})
        inner_secret_ref = weakref.ref(inner_view.options["token"])
        with use_provider_config_view(outer_view):
            with use_provider_config_view(inner_view):
                nested_ctx = contextvars.copy_context()
                assert nested_ctx.run(get_active_provider_config_view) is inner_view
            del inner_view
            gc.collect()
            assert inner_secret_ref() is None  # revoked frame must not retain old view/secret
            assert nested_ctx.run(get_active_provider_config_view) is outer_view
        resolved_after_outer = nested_ctx.run(get_active_provider_config_view)
        assert resolved_after_outer is not None
        assert resolved_after_outer.options["region"] == "region-b"

        # 4. Outer None suppression + inner override: inner exit falls back to None (not host resolver),
        #    and outer exit then falls back to host resolver (region-b).
        inner_under_none = SandboxProviderConfigView(provider_id="inner", factory_path="inner:P", options={"region": "inner"})
        with use_provider_config_view(None):
            with use_provider_config_view(inner_under_none):
                suppressed_ctx = contextvars.copy_context()
                assert suppressed_ctx.run(get_active_provider_config_view) is inner_under_none
            assert suppressed_ctx.run(get_active_provider_config_view) is None
        resolved_after_none = suppressed_ctx.run(get_active_provider_config_view)
        assert resolved_after_none is not None
        assert resolved_after_none.options["region"] == "region-b"
    finally:
        reset_sandbox_provider()


def test_blocking_io_detectors_include_sandbox_api_scan_root() -> None:
    from support.detectors import blocking_io_changed, blocking_io_static, thread_boundaries

    expected_path = REPO_ROOT / "backend" / "packages" / "sandbox-api" / "deerflow_sandbox_api"
    assert expected_path in blocking_io_static.DEFAULT_SCAN_PATHS
    assert expected_path in thread_boundaries.DEFAULT_SCAN_PATHS
    assert blocking_io_static._scan_root("backend/packages/sandbox-api/deerflow_sandbox_api/provider.py") == "backend/packages/sandbox-api/deerflow_sandbox_api"
    assert "backend/packages/sandbox-api/deerflow_sandbox_api" in blocking_io_changed.SCAN_ROOTS


def test_config_view_contextvar_override_suppression_and_host_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.sandbox import bind_sandbox_config
    from deerflow.sandbox.sandbox_provider import reset_sandbox_provider

    reset_sandbox_provider()
    try:
        assert get_active_provider_config_view() is None

        bound_spec = bind_sandbox_config(
            SandboxConfig(
                use="example.external_sandbox:ExternalSandboxProvider",
                options={"custom_key": "custom-secret"},
            )
        )

        # Reading the view must be pure in-memory with zero config disk I/O.
        # Patch BOTH the canonical deerflow.config symbol AND sandbox_provider's local binding.
        def _fail_disk_io(*_args, **_kwargs):
            raise AssertionError("unexpected disk I/O")

        monkeypatch.setattr("deerflow.config.get_app_config", _fail_disk_io)
        monkeypatch.setattr("deerflow.sandbox.sandbox_provider.get_app_config", _fail_disk_io)
        host_view = get_active_provider_config_view()
        assert host_view is not None
        assert get_active_provider_config_view() is host_view  # cached per active binding identity
        assert host_view.provider_id == bound_spec.provider_id
        assert host_view.factory_path == bound_spec.factory_path
        assert host_view.config_fingerprint == bound_spec.config_fingerprint
        assert host_view.options["custom_key"] == "custom-secret"
        assert not hasattr(host_view, "capabilities")

        override = SandboxProviderConfigView(
            provider_id="override",
            factory_path="override:Provider",
            options={"k": "v"},
            config_fingerprint="fp-override",
        )
        with use_provider_config_view(override):
            assert get_active_provider_config_view() is override
            # Explicit None suppresses both outer override and host binding.
            with use_provider_config_view(None):
                assert get_active_provider_config_view() is None
            assert get_active_provider_config_view() is override

        # Exceptions restore the previous context cleanly.
        with pytest.raises(RuntimeError, match="boom"):
            with use_provider_config_view(override):
                assert get_active_provider_config_view() is override
                raise RuntimeError("boom")

        restored = get_active_provider_config_view()
        assert restored == host_view
    finally:
        reset_sandbox_provider()
    # Clearing the active binding must immediately drop the cached host view pair.
    import deerflow.sandbox.sandbox_provider as sandbox_provider_mod

    assert sandbox_provider_mod._cached_provider_config_view_pair is None
    assert get_active_provider_config_view() is None


def test_register_provider_config_view_resolver_register_and_unregister() -> None:
    import deerflow_sandbox_api.config_view as config_view_mod

    custom_view = SandboxProviderConfigView(
        provider_id="custom",
        factory_path="custom:Provider",
        options={"region": "ap-east"},
        config_fingerprint="fp-custom",
    )
    previous_resolver = config_view_mod._provider_config_view_resolver
    try:
        register_provider_config_view_resolver(lambda: custom_view)
        assert get_active_provider_config_view() is custom_view

        register_provider_config_view_resolver(None)
        assert get_active_provider_config_view() is None
    finally:
        register_provider_config_view_resolver(previous_resolver)


# ── 6. Workflow structure & security invariants ───────────────────────────────


def test_sandbox_api_workflows_follow_security_and_two_job_contracts() -> None:
    check_wf = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "sandbox-api-check.yml").read_text(encoding="utf-8"))
    publish_wf = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "publish-sandbox-api.yml").read_text(encoding="utf-8"))
    replay_wf = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "replay-e2e.yml").read_text(encoding="utf-8"))

    def _find_step_index(steps: list[dict], predicate) -> int:
        matches = [idx for idx, step in enumerate(steps) if predicate(step)]
        assert len(matches) == 1, f"expected exactly 1 matching step, got {matches}"
        return matches[0]

    assert check_wf["permissions"] == {"contents": "read"}
    assert check_wf["concurrency"]["cancel-in-progress"] is True
    assert "check-sandbox-api" in check_wf["jobs"]
    check_job = check_wf["jobs"]["check-sandbox-api"]
    assert "draft == false" in str(check_job["if"])
    assert check_job["timeout-minutes"] > 0

    check_on = check_wf.get("on") or check_wf.get(True)
    assert set(check_on["pull_request"]["types"]) == {"opened", "synchronize", "reopened", "ready_for_review"}
    assert check_on["push"]["branches"] == ["main", "*-dev"]
    required_paths = {
        "backend/packages/sandbox-api/**",
        "backend/packages/harness/pyproject.toml",
        "backend/packages/harness/deerflow/sandbox/**",
        "backend/packages/harness/deerflow/config/paths.py",
        "backend/packages/harness/deerflow/config/sandbox_config.py",
        "backend/packages/harness/deerflow/skills/projection.py",
        "backend/packages/harness/deerflow/community/**",
        "backend/pyproject.toml",
        "backend/uv.lock",
        "backend/tests/test_sandbox_api_contract.py",
        ".github/workflows/sandbox-api-check.yml",
        ".github/workflows/publish-sandbox-api.yml",
    }
    assert required_paths <= set(check_on["pull_request"]["paths"])
    assert required_paths <= set(check_on["push"]["paths"])

    check_steps = check_job["steps"]
    idx_check_co = _find_step_index(check_steps, lambda s: str(s.get("uses", "")).startswith("actions/checkout@"))
    idx_check_py = _find_step_index(check_steps, lambda s: str(s.get("uses", "")).startswith("actions/setup-python@"))
    idx_check_uv = _find_step_index(check_steps, lambda s: str(s.get("uses", "")).startswith("astral-sh/setup-uv@"))
    idx_check_test = _find_step_index(
        check_steps,
        lambda s: "uv lock --check" in str(s.get("run", "")) and "uv sync --locked" in str(s.get("run", "")) and "pytest tests/test_sandbox_api_contract.py" in str(s.get("run", "")),
    )
    idx_check_build = _find_step_index(
        check_steps,
        lambda s: "uv build --package deerflow-sandbox-api --out-dir ../dist-sandbox-api" in str(s.get("run", "")),
    )
    idx_check_smoke = _find_step_index(
        check_steps,
        lambda s: "--no-deps" in str(s.get("run", "")) and "py.typed" in str(s.get("run", "")) and "forbidden not in sys.modules" in str(s.get("run", "")),
    )
    assert idx_check_co < idx_check_py < idx_check_uv < idx_check_test < idx_check_build < idx_check_smoke

    expected_forbidden_tuple = '("deerflow", "pydantic", "regex", "redis", "httpx", "langchain", "langgraph", "fastapi")'
    assert expected_forbidden_tuple in check_steps[idx_check_smoke]["run"]

    assert publish_wf["permissions"] == {"contents": "read"}
    assert publish_wf["concurrency"]["cancel-in-progress"] is False
    publish_on = publish_wf.get("on") or publish_wf.get(True)
    assert set(publish_on.keys()) == {"push", "workflow_dispatch"}
    assert publish_on["push"]["tags"] == ["sandbox-api-v*"]
    publish_input = publish_on["workflow_dispatch"]["inputs"]["publish"]
    assert publish_input["type"] == "boolean"
    assert publish_input["default"] is False
    assert list(publish_wf["jobs"].keys()) == ["build", "publish"]

    build_job = publish_wf["jobs"]["build"]
    publish_job = publish_wf["jobs"]["publish"]

    assert build_job["permissions"] == {"contents": "read"}
    assert build_job["timeout-minutes"] > 0
    build_steps = build_job["steps"]
    idx_pub_co = _find_step_index(build_steps, lambda s: str(s.get("uses", "")).startswith("actions/checkout@"))
    idx_pub_py = _find_step_index(build_steps, lambda s: str(s.get("uses", "")).startswith("actions/setup-python@"))
    idx_pub_uv = _find_step_index(build_steps, lambda s: str(s.get("uses", "")).startswith("astral-sh/setup-uv@"))
    idx_pub_ver = _find_step_index(
        build_steps,
        lambda s: "pyproject.toml" in str(s.get("run", "")) and "SANDBOX_API_VERSION" in str(s.get("run", "")) and "refs/tags/sandbox-api-v" in str(s.get("run", "")),
    )
    idx_pub_test = _find_step_index(
        build_steps,
        lambda s: "uv lock --check" in str(s.get("run", "")) and "uv sync --locked" in str(s.get("run", "")) and "pytest tests/test_sandbox_api_contract.py" in str(s.get("run", "")),
    )
    idx_pub_build = _find_step_index(
        build_steps,
        lambda s: "uv build --package deerflow-sandbox-api --out-dir ../dist-sandbox-api" in str(s.get("run", "")),
    )
    idx_pub_smoke = _find_step_index(
        build_steps,
        lambda s: "--no-deps" in str(s.get("run", "")) and "py.typed" in str(s.get("run", "")) and "forbidden not in sys.modules" in str(s.get("run", "")),
    )
    idx_pub_upload = _find_step_index(build_steps, lambda s: str(s.get("uses", "")).startswith("actions/upload-artifact@"))
    assert idx_pub_co < idx_pub_py < idx_pub_uv < idx_pub_ver < idx_pub_test < idx_pub_build < idx_pub_smoke < idx_pub_upload
    assert len(build_steps[idx_pub_upload]["uses"].split("@", 1)[1]) == 40
    # Check and publish smoke scripts must stay identical so publish never weakens verification.
    assert build_steps[idx_pub_smoke]["run"] == check_steps[idx_check_smoke]["run"]

    assert publish_job["needs"] == "build"
    assert publish_job["timeout-minutes"] > 0
    assert "bytedance/deer-flow" in publish_job["if"]
    # Dispatch on a tag ref with publish=false must stay a dry-run, and manual publish=true is restricted to main or release tags.
    assert "github.event_name == 'push' && startsWith(github.ref, 'refs/tags/sandbox-api-v')" in publish_job["if"]
    assert "github.event_name == 'workflow_dispatch' && inputs.publish == true && (github.ref == 'refs/heads/main' || startsWith(github.ref, 'refs/tags/sandbox-api-v'))" in publish_job["if"]
    assert publish_job["permissions"] == {"contents": "read", "id-token": "write"}
    assert publish_job["environment"] == "pypi-sandbox-api"

    pub_steps = publish_job["steps"]
    idx_dl = _find_step_index(pub_steps, lambda s: str(s.get("uses", "")).startswith("actions/download-artifact@"))
    idx_pypi = _find_step_index(pub_steps, lambda s: str(s.get("uses", "")).startswith("pypa/gh-action-pypi-publish@"))
    assert idx_dl < idx_pypi
    assert len(pub_steps[idx_dl]["uses"].split("@", 1)[1]) == 40
    assert len(pub_steps[idx_pypi]["uses"].split("@", 1)[1]) == 40
    assert pub_steps[idx_pypi]["with"]["packages-dir"] == "dist-sandbox-api/"
    assert build_steps[idx_pub_upload]["with"]["name"] == pub_steps[idx_dl]["with"]["name"] == "sandbox-api-dist"

    replay_on = replay_wf.get("on") or replay_wf.get(True)
    assert "backend/packages/sandbox-api/**" in replay_on["push"]["paths"]
    assert "backend/packages/sandbox-api/**" in replay_on["pull_request"]["paths"]
