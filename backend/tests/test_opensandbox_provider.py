"""Unit tests for the optional OpenSandbox community provider.

The real ``opensandbox`` SDK is deliberately not required for this suite.  The
tests pin DeerFlow's adapter contract with a small synchronous fake: lazy
dependency loading, scoped lifecycle reuse, command forwarding, native file
transport, search parsing, path guards, and terminal-session eviction.
"""

from __future__ import annotations

import asyncio
import base64
import errno
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import types
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from langgraph.runtime import Runtime
from support.remote_search import RemoteSearchContract, remote_search_env, requires_search_tools

from deerflow.community.opensandbox.provider import OpenSandboxProvider, _import_sdk, _SkillUploadError
from deerflow.community.opensandbox.sandbox import OpenSandboxSandbox
from deerflow.config import ExtensionsConfig, SkillsConfig
from deerflow.config.extensions_config import SkillStateConfig
from deerflow.config.paths import Paths, SkillSandboxScope
from deerflow.sandbox.exceptions import SandboxCapacityExceededError, SandboxRuntimeError
from deerflow.sandbox.identity import derive_sandbox_scope_token
from deerflow.sandbox.middleware import SandboxMiddleware
from deerflow.sandbox.read_failure import ReadFailureText
from deerflow.sandbox.sandbox_provider import reset_sandbox_provider, set_sandbox_provider
from deerflow.sandbox.skill_view import SHARED_THREAD_SKILL_VIEW_STATE_KEY
from deerflow.skills.projection import get_thread_skill_projection_paths
from deerflow.skills.storage import get_or_new_user_skill_storage


@dataclass
class _Message:
    text: str


@dataclass
class _Result:
    text: str | None


@dataclass
class _Logs:
    stdout: list[_Message] = field(default_factory=list)
    stderr: list[_Message] = field(default_factory=list)


@dataclass
class _Execution:
    exit_code: int | None = 0
    logs: _Logs = field(default_factory=_Logs)
    result: list[_Result] = field(default_factory=list)


def _execution(*, stdout: tuple[str, ...] = (), stderr: tuple[str, ...] = (), result: tuple[str, ...] = (), exit_code: int | None = 0) -> _Execution:
    return _Execution(
        exit_code=exit_code,
        logs=_Logs(
            stdout=[_Message(text) for text in stdout],
            stderr=[_Message(text) for text in stderr],
        ),
        result=[_Result(text) for text in result],
    )


@dataclass
class _FakeRunCommandOpts:
    background: bool = False
    working_directory: str | None = None
    timeout: timedelta | None = None
    uid: int | None = None
    gid: int | None = None
    envs: dict[str, str] | None = None


class _FakeFiles:
    def __init__(self, owner: _FakeRemote) -> None:
        self._owner = owner
        self.calls: list[tuple[str, str]] = []

    def _guard(self) -> None:
        if self._owner.file_error is not None:
            raise self._owner.file_error

    def read_file(self, path: str, *, encoding: str = "utf-8") -> str:
        self._guard()
        self.calls.append(("read_file", path))
        if path not in self._owner.file_data:
            raise FileNotFoundError(path)
        return self._owner.file_data[path].decode(encoding, errors="replace")

    def read_bytes(self, path: str) -> bytes:
        self._guard()
        self.calls.append(("read_bytes", path))
        if path not in self._owner.file_data:
            raise FileNotFoundError(path)
        return self._owner.file_data[path]

    def read_bytes_stream(self, path: str):
        self._guard()
        self.calls.append(("read_bytes_stream", path))
        if path not in self._owner.file_data:
            raise FileNotFoundError(path)
        data = self._owner.file_data[path]
        try:
            yield from (data[index : index + 3] for index in range(0, len(data), 3))
        finally:
            self._owner.stream_closed = True

    def write_file(self, path: str, data: str | bytes, *, mode: int = 755) -> None:
        self._guard()
        self.calls.append(("write_file", path))
        self._owner.file_data[path] = data.encode() if isinstance(data, str) else bytes(data)
        parent = path.rsplit("/", 1)[0]
        while parent:
            self._owner.directories.add(parent)
            parent = parent.rsplit("/", 1)[0]


class _FakeCommands:
    def __init__(self, owner: _FakeRemote) -> None:
        self._owner = owner
        self.calls: list[tuple[str, _FakeRunCommandOpts | None]] = []

    def run(self, command: str, *, opts: _FakeRunCommandOpts | None = None) -> _Execution:
        self.calls.append((command, opts))
        if self._owner.command_error is not None:
            raise self._owner.command_error
        if command.startswith("mkdir -p /mnt/user-data/"):
            return _execution(stderr=("bootstrap failed",), exit_code=self._owner.bootstrap_exit_code)
        if command == "true":
            return _execution(exit_code=self._owner.health_exit_code)
        if command == "mixed-output":
            return _execution(stdout=("out-1", "out-2"), stderr=("err-1",), exit_code=7)
        if command == "result-output":
            return _execution(stdout=("stdout",), result=("result",), stderr=("stderr",))
        if command == "silent-failure":
            return _execution(exit_code=9)
        if command == "missing-complete":
            return _execution(stderr=("stream ended",), exit_code=None)
        if "__DF_OUTPUT_SYNC__" in command:
            listing = "\0".join(self._owner.file_data) + "\0" if self._owner.file_data else ""
            return _execution(stdout=(base64.b64encode(listing.encode()).decode(), "__DF_OUTPUT_SYNC__:0:0:0"))
        if "__DF_SEARCH_STATUS__:" in command:
            return self._search(command)
        if command.startswith("find ") or "find -H " in command:
            return self._find(command)
        if command.startswith(("grep ", "{ grep ")):
            return self._grep(command)
        return _execution()

    def _find(self, command: str) -> _Execution:
        match = re.search(r"(?:^|[\s;{])find(?:\s+-[HLP])*\s+(\S+)", command)
        root = (match.group(1).strip("'\"") if match else "").rstrip("/") or "/"
        include_dirs = "-type d" in command
        paths = list(self._owner.file_data)
        if include_dirs:
            paths.extend(self._owner.directories)
        matches = sorted(path for path in set(paths) if path == root or path.startswith(f"{root}/"))
        if "__DF_FIND_STATUS__:" in command:
            status = 0 if matches else 1
            marker = "__DF_FIND_STATUS__:0" if matches else "__DF_FIND_STATUS__:missing"
            stdout = (*matches, "", marker) if matches else ("", marker)
            return _execution(stdout=stdout, exit_code=status)
        return _execution(stdout=tuple(matches))

    def _grep(self, command: str) -> _Execution:
        tokens = shlex.split(command)
        pattern = tokens[tokens.index("-e") + 1]
        root = tokens[tokens.index("-e") + 2].rstrip("/")
        flags = 0 if "-i" not in tokens else re.IGNORECASE
        literal = "-F" in tokens
        rows: list[str] = []
        for path, data in sorted(self._owner.file_data.items()):
            if path != root and not path.startswith(f"{root}/"):
                continue
            for line_number, line in enumerate(data.decode(errors="replace").splitlines(), start=1):
                matched = pattern.lower() in line.lower() if literal and flags else pattern in line if literal else re.search(pattern, line, flags) is not None
                if matched:
                    rows.append(f"{path}:{line_number}:{line}")
        if self._owner.grep_duplicate_rows:
            rows.extend(rows)
        return _execution(stdout=tuple(rows))

    def _search(self, command: str) -> _Execution:
        # remote_search_command: a root-existence check, then the wrapped search and its status marker.
        root = shlex.split(re.search(r"\[ ! -e (.+?) \]; then", command).group(1))[0].rstrip("/") or "/"
        paths = set(self._owner.file_data) | set(self._owner.directories)
        if not any(path == root or path.startswith(f"{root}/") for path in paths):
            return _execution(stdout=("__DF_SEARCH_STATUS__:missing",))
        inner = command[command.index("{ ") + 2 : command.index('; echo $? > "$_st"; }')]
        if inner.startswith("find "):
            rows, status = [message.text for message in self._find(inner).logs.stdout], 0
        else:
            rows = [message.text for message in self._grep(inner).logs.stdout]
            status = 0 if rows else 1
        return _execution(stdout=(*rows, "", f"__DF_SEARCH_STATUS__:{status}"))


class _FakeRemote:
    def __init__(self, remote_id: str, *, bootstrap_exit_code: int | None = 0) -> None:
        self.id = remote_id
        self.bootstrap_exit_code = bootstrap_exit_code
        self.health_exit_code: int | None = 0
        self.command_error: Exception | None = None
        self.file_error: Exception | None = None
        self.renew_error: Exception | None = None
        self.destroy_error: Exception | None = None
        self.renew_calls: list[timedelta] = []
        self.destroy_calls = 0
        self.file_data: dict[str, bytes] = {}
        self.directories: set[str] = set()
        self.stream_closed = False
        self.grep_duplicate_rows = False
        self.commands = _FakeCommands(self)
        self.files = _FakeFiles(self)

    def renew(self, timeout: timedelta) -> None:
        self.renew_calls.append(timeout)
        if self.renew_error is not None:
            raise self.renew_error

    def destroy(self) -> None:
        self.destroy_calls += 1
        if self.destroy_error is not None:
            raise self.destroy_error


class _FakeSandboxClass:
    def __init__(self, remote_factory=None) -> None:
        self.remote_factory = remote_factory
        self.create_calls: list[dict[str, Any]] = []
        self.remotes: list[_FakeRemote] = []

    def create(self, image: str, **kwargs: Any) -> _FakeRemote:
        self.create_calls.append({"image": image, **kwargs})
        index = len(self.remotes) + 1
        remote = self.remote_factory(index) if self.remote_factory is not None else _FakeRemote(f"remote-{index}")
        self.remotes.append(remote)
        return remote


class _FakeConnectionConfig:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs


class _TerminalApiError(RuntimeError):
    def __init__(self, message: str, status_code: int = 404) -> None:
        super().__init__(message)
        self.status_code = status_code


def _stub_config(attrs: dict[str, Any] | None = None) -> types.SimpleNamespace:
    values = {"idle_timeout": 0, **(attrs or {})}
    return types.SimpleNamespace(sandbox=types.SimpleNamespace(**values), skills=SkillsConfig())


def _install(monkeypatch: pytest.MonkeyPatch, *, sdk: _FakeSandboxClass | None = None, config: dict[str, Any] | None = None) -> tuple[OpenSandboxProvider, _FakeSandboxClass]:
    fake_sdk = sdk or _FakeSandboxClass()
    monkeypatch.setattr("deerflow.community.opensandbox.provider.get_app_config", lambda: _stub_config(config))
    monkeypatch.setattr(OpenSandboxProvider, "_prepare_new_skill_view", lambda *a, **kw: None)
    monkeypatch.setattr(
        "deerflow.community.opensandbox.provider._import_sdk",
        lambda: (fake_sdk, _FakeConnectionConfig, _FakeRunCommandOpts),
    )
    return OpenSandboxProvider(), fake_sdk


def _box(
    remote: _FakeRemote,
    *,
    on_terminal_failure=None,
    default_env=None,
    sandbox_timeout: timedelta | None = None,
    default_command_timeout: float = 600,
) -> OpenSandboxSandbox:
    return OpenSandboxSandbox(
        "sandbox-id",
        remote,
        run_command_opts_cls=_FakeRunCommandOpts,
        default_env=default_env,
        sandbox_timeout=sandbox_timeout,
        default_command_timeout=default_command_timeout,
        on_terminal_failure=on_terminal_failure,
    )


def test_wait_policy_preserves_the_legacy_soft_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sdk = _install(monkeypatch, config={"replicas": 1, "overflow_policy": "wait"})
    try:
        provider.acquire("thread-1")
        provider.acquire("thread-2")
        assert len(sdk.create_calls) == 2
    finally:
        provider.shutdown()


def _record_manager_kills(monkeypatch: pytest.MonkeyPatch, *, live: str | None = None) -> list[str]:
    killed: list[str] = []

    def info(remote_id: str):
        state = "Running" if remote_id == live and remote_id not in killed else "Terminated"
        return types.SimpleNamespace(status=types.SimpleNamespace(state=state))

    manager = types.SimpleNamespace(kill_sandbox=killed.append, get_sandbox_info=info, close=lambda: None)
    monkeypatch.setattr("deerflow.community.opensandbox.provider._import_manager", lambda: (types.SimpleNamespace(create=lambda config: manager), object))
    return killed


@pytest.mark.parametrize(("elapsed", "expected_evictions"), [(59, 1), (60, 0)])
def test_wait_policy_counts_failed_eviction_until_remote_expiry(monkeypatch: pytest.MonkeyPatch, elapsed: int, expected_evictions: int) -> None:
    killed = _record_manager_kills(monkeypatch)
    now = 100.0
    monkeypatch.setattr("deerflow.community.opensandbox.provider.time", types.SimpleNamespace(monotonic=lambda: now))
    provider, sdk = _install(monkeypatch, config={"replicas": 2, "overflow_policy": "wait", "sandbox_timeout": 60})
    try:
        provider.release(provider.acquire("first"))
        provider.acquire("busy")
        sdk.remotes[0].destroy_error = RuntimeError("synthetic deletion timeout")
        replacement = provider.acquire("replacement")
        assert sdk.remotes[0].destroy_calls == 1

        # Leave one warm remote beside the unconfirmed deletion. Only after
        # expiry can another thread start without evicting the warm remote.
        provider.delete_thread_storage("busy", user_id=None)
        provider.release(replacement)
        now += elapsed
        provider.acquire("next")
        assert sdk.remotes[2].destroy_calls == expected_evictions
    finally:
        provider.shutdown()
    assert killed == ([sdk.remotes[0].id] if elapsed < 60 else [])


def test_wait_policy_keeps_a_failed_eviction_when_the_same_thread_is_evicted_again(monkeypatch: pytest.MonkeyPatch) -> None:
    killed = _record_manager_kills(monkeypatch)
    provider, sdk = _install(monkeypatch, config={"replicas": 1, "overflow_policy": "wait", "sandbox_timeout": 0})
    try:
        provider.release(provider.acquire("first"))
        sdk.remotes[0].destroy_error = RuntimeError("synthetic deletion timeout")
        provider.release(provider.acquire("other"))
        provider.release(provider.acquire("first"))
        provider.acquire("last")

        assert [remote.destroy_calls for remote in sdk.remotes] == [1, 1, 1, 0]
        # Deleting the new remote for "first" cannot settle the original timeout.
        assert provider._replica_count() == (1, 2)
    finally:
        provider.shutdown()
    assert killed == [sdk.remotes[0].id]


def test_reject_policy_enforces_capacity_and_transfers_warm_slots(monkeypatch: pytest.MonkeyPatch) -> None:
    killed = _record_manager_kills(monkeypatch)
    provider, sdk = _install(monkeypatch, config={"replicas": 1, "overflow_policy": "reject"})
    try:
        first_id = provider.acquire("thread-1")
        with pytest.raises(SandboxCapacityExceededError) as caught:
            provider.acquire("thread-2")
        assert caught.value.details["code"] == SandboxCapacityExceededError.CODE
        assert caught.value.details["active"] == 1
        assert caught.value.details["replicas"] == 1
        assert caught.value.details["retryable"] is True
        assert caught.value.details["retry_after_seconds"] == OpenSandboxProvider.CAPACITY_RETRY_AFTER_SECONDS
        assert len(sdk.create_calls) == 1

        provider.release(first_id)
        second_id = provider.acquire("thread-2")
        assert sdk.remotes[0].destroy_calls == 1
        assert killed == []
        assert len(sdk.create_calls) == 2
        with pytest.raises(SandboxCapacityExceededError):
            provider.acquire("thread-3")
        assert len(sdk.create_calls) == 2
        assert provider.get(second_id) is not None
    finally:
        provider.shutdown()


def test_reject_policy_reserves_capacity_during_inflight_create(monkeypatch: pytest.MonkeyPatch) -> None:
    first_create_entered = threading.Event()
    release_first_create = threading.Event()
    second_finished = threading.Event()
    factory_calls = 0

    def remote_factory(index: int) -> _FakeRemote:
        nonlocal factory_calls
        factory_calls += 1
        if factory_calls == 1:
            first_create_entered.set()
            assert release_first_create.wait(timeout=5)
        return _FakeRemote(f"remote-{factory_calls}")

    provider, sdk = _install(
        monkeypatch,
        sdk=_FakeSandboxClass(remote_factory=remote_factory),
        config={"replicas": 1, "overflow_policy": "reject"},
    )
    results: dict[str, str] = {}
    errors: dict[str, Exception] = {}

    def acquire(name: str) -> None:
        try:
            results[name] = provider.acquire(name)
        except Exception as exc:
            errors[name] = exc
        finally:
            if name == "thread-2":
                second_finished.set()

    first = threading.Thread(target=acquire, args=("thread-1",))
    second = threading.Thread(target=acquire, args=("thread-2",))
    try:
        first.start()
        assert first_create_entered.wait(timeout=5)
        second.start()
        assert second_finished.wait(timeout=5)
        assert isinstance(errors.get("thread-2"), SandboxCapacityExceededError)
        assert errors["thread-2"].details["reserved"] == 1
        assert len(sdk.create_calls) == 1
    finally:
        release_first_create.set()
        first.join(timeout=5)
        second.join(timeout=5)
        provider.shutdown()
    assert not first.is_alive()
    assert not second.is_alive()
    assert "thread-1" not in errors
    assert results["thread-1"]


def test_reject_policy_releases_capacity_after_create_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    factory_calls = 0

    def fail_first_create(index: int) -> _FakeRemote:
        nonlocal factory_calls
        factory_calls += 1
        if factory_calls == 1:
            raise RuntimeError("synthetic create failure")
        return _FakeRemote(f"remote-{factory_calls}")

    provider, sdk = _install(
        monkeypatch,
        sdk=_FakeSandboxClass(remote_factory=fail_first_create),
        config={"replicas": 1, "overflow_policy": "reject"},
    )
    try:
        with pytest.raises(RuntimeError, match="synthetic create failure"):
            provider.acquire("thread-1")
        assert provider.acquire("thread-2")
        assert len(sdk.create_calls) == 2
    finally:
        provider.shutdown()


def test_reject_policy_keeps_a_reclaimed_warm_slot_counted_until_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sdk = _install(monkeypatch, config={"replicas": 1, "overflow_policy": "reject"})
    competing: list[BaseException] = []
    prepare = provider._prepare_new_skill_view

    def prepare_then_compete(sandbox, *, thread_id, user_id):
        prepare(sandbox, thread_id=thread_id, user_id=user_id)
        if thread_id == "thread-1" and sdk.create_calls and not competing:
            # The reclaimed sandbox has left the warm pool but is not active yet.
            try:
                provider.acquire("thread-2")
            except SandboxCapacityExceededError as exc:
                competing.append(exc)

    try:
        provider.release(provider.acquire("thread-1"))
        monkeypatch.setattr(provider, "_prepare_new_skill_view", prepare_then_compete)
        assert provider.acquire("thread-1")
        assert len(competing) == 1
        assert competing[0].details["reserved"] == 1
        assert len(sdk.create_calls) == 1
        assert provider._reserved_creates == set()
    finally:
        provider.shutdown()


def test_reject_policy_counts_an_idle_sandbox_until_its_deletion_finishes(monkeypatch: pytest.MonkeyPatch) -> None:
    _record_manager_kills(monkeypatch)
    provider, sdk = _install(monkeypatch, config={"replicas": 1, "overflow_policy": "reject"})
    deleting, finish = threading.Event(), threading.Event()
    try:
        provider.release(provider.acquire("thread-1"))
        remote = sdk.remotes[0]

        def slow_destroy() -> None:
            deleting.set()
            assert finish.wait(timeout=5)
            remote.destroy_calls += 1

        remote.destroy = slow_destroy
        reaper = threading.Thread(target=provider._reap_expired_warm, args=(1e-9,))
        reaper.start()
        assert deleting.wait(timeout=5)
        with pytest.raises(SandboxCapacityExceededError) as caught:
            provider.acquire("thread-2")
        assert caught.value.details["transitioning"] == 1
        assert len(sdk.create_calls) == 1
        finish.set()
        reaper.join(timeout=5)
        assert provider.acquire("thread-2")
        assert len(sdk.create_calls) == 2
    finally:
        finish.set()
        provider.shutdown()


def test_reject_policy_refuses_a_replacement_when_eviction_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sdk = _install(monkeypatch, config={"replicas": 2, "overflow_policy": "reject"})
    try:
        provider.acquire("busy")
        provider.release(provider.acquire("thread-1"))
        killed = _record_manager_kills(monkeypatch, live=sdk.remotes[1].id)
        sdk.remotes[1].destroy_error = RuntimeError("synthetic deletion timeout")
        for thread_id in ("thread-2", "thread-3"):
            with pytest.raises(SandboxCapacityExceededError) as caught:
                provider.acquire(thread_id)
            assert caught.value.details["transitioning"] == 1
        assert len(sdk.create_calls) == 2
        assert provider._reserved_creates == set()

        # A free slot permits another remote for thread-1, but its successful
        # eviction must not release the slot held by the original remote.
        provider.delete_thread_storage("busy", user_id=None)
        provider.release(provider.acquire("thread-1"))
        provider.acquire("thread-2")
        with pytest.raises(SandboxCapacityExceededError) as caught:
            provider.acquire("thread-3")
        assert caught.value.details["transitioning"] == 1
    finally:
        provider.shutdown()
    assert killed == [sdk.remotes[1].id]


def test_reject_policy_hands_a_failed_reclaim_back_to_the_pool_atomically(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sdk = _install(monkeypatch, config={"replicas": 2, "overflow_policy": "reject"})
    try:
        provider.release(provider.acquire("thread-1"))

        def failing_upload(sandbox, *, thread_id, user_id):
            raise _SkillUploadError("synthetic skill upload failure")

        counted_twice: list[bool] = []
        release = provider._release_reservation

        def observe_release(sandbox_id: str) -> None:
            with provider._lock:
                counted_twice.append(sandbox_id in provider._reserved_creates and sandbox_id in provider._warm_pool)
            release(sandbox_id)

        monkeypatch.setattr(provider, "_prepare_new_skill_view", failing_upload)
        monkeypatch.setattr(provider, "_release_reservation", observe_release)
        with pytest.raises(_SkillUploadError):
            provider.acquire("thread-1")
        assert counted_twice == [False]
        assert len(provider._warm_pool) == 1
        assert provider._reserved_creates == set()
        assert sdk.remotes[0].destroy_calls == 0
    finally:
        provider.shutdown()


def test_burst_policy_warns_that_opensandbox_keeps_the_soft_cap(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="deerflow.community.opensandbox.provider"):
        provider, sdk = _install(monkeypatch, config={"replicas": 1, "overflow_policy": "burst"})
    try:
        assert "overflow_policy 'burst' is E2B-only" in caplog.text
        provider.acquire("thread-1")
        provider.acquire("thread-2")
        assert len(sdk.create_calls) == 2
    finally:
        provider.shutdown()


def test_missing_sdk_has_actionable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    for module_name in (
        "opensandbox",
        "opensandbox.sync",
        "opensandbox.config.connection_sync",
        "opensandbox.models.execd",
    ):
        monkeypatch.setitem(sys.modules, module_name, None)
    with pytest.raises(ImportError, match=r"deerflow-harness\[opensandbox\]"):
        _import_sdk()


def test_provider_defers_sdk_import_until_acquire(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("deerflow.community.opensandbox.provider.get_app_config", lambda: _stub_config())
    calls = 0

    def fail_if_called():
        nonlocal calls
        calls += 1
        raise AssertionError("SDK imported")

    monkeypatch.setattr("deerflow.community.opensandbox.provider._import_sdk", fail_if_called)
    provider = OpenSandboxProvider()
    assert calls == 0
    with pytest.raises(AssertionError, match="SDK imported"):
        provider.acquire("thread", user_id="user")
    assert calls == 1
    provider.shutdown()


def test_create_passes_connection_lifetime_scope_and_environment(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    provider, sdk = _install(
        monkeypatch,
        config={
            "image": "python:3.12",
            "api_key": "secret",
            "domain": "sandbox.example",
            "protocol": "https",
            "request_timeout": 12,
            "ready_timeout": 18,
            "sandbox_timeout": 7200,
            "use_server_proxy": True,
            # Already resolved by AppConfig at load time; a value that starts
            # with $ is the secret itself, not another reference.
            "environment": {"BASE": "1", "TOKEN": "$2b$12$resolved-secret"},
        },
    )
    provider.acquire("thread-1", user_id="user-1")
    call = sdk.create_calls[0]
    assert call["image"] == "python:3.12"
    assert call["timeout"] == timedelta(seconds=7200)
    assert call["ready_timeout"] == timedelta(seconds=18)
    assert call["env"] == {"BASE": "1", "TOKEN": "$2b$12$resolved-secret"}
    assert call["metadata"] == {
        "deer_flow_provider": "opensandbox",
        "deer_flow_thread": "thread-1",
        "deer_flow_user": "user-1",
    }
    assert call["connection_config"].kwargs == {
        "api_key": "secret",
        "domain": "sandbox.example",
        "protocol": "https",
        "request_timeout": timedelta(seconds=12),
        "use_server_proxy": True,
    }
    assert "unauthenticated localhost:8080" not in caplog.text
    assert "remote OpenSandbox domain uses HTTP" not in caplog.text
    provider.shutdown()


def test_missing_connection_config_warns_about_sdk_default(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.delenv("OPEN_SANDBOX_API_KEY", raising=False)
    monkeypatch.delenv("OPEN_SANDBOX_DOMAIN", raising=False)

    provider, _ = _install(monkeypatch)

    assert any(record.levelno == logging.WARNING and "unauthenticated localhost:8080" in record.getMessage() for record in caplog.records)
    assert "remote OpenSandbox domain uses HTTP" not in caplog.text
    provider.shutdown()


def test_remote_http_connection_warns_without_logging_api_key(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="deerflow.community.opensandbox.provider")
    provider, _ = _install(
        monkeypatch,
        config={"api_key": "not-a-real-secret", "domain": "sandbox.example", "protocol": "http"},
    )

    assert any(record.levelno == logging.WARNING and "remote OpenSandbox domain uses HTTP" in record.getMessage() for record in caplog.records)
    assert "not-a-real-secret" not in caplog.text
    provider.shutdown()


def test_null_sandbox_timeout_uses_default(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sdk = _install(monkeypatch, config={"sandbox_timeout": None})

    provider.acquire("thread-1", user_id="user-1")

    assert sdk.create_calls[0]["timeout"] == timedelta(hours=4)
    provider.shutdown()


@pytest.mark.parametrize(("configured", "expected"), [({}, False), ({"secure_access": None}, False), ({"secure_access": False}, False), ({"secure_access": True}, True)])
def test_create_forwards_secure_access(monkeypatch: pytest.MonkeyPatch, configured: dict[str, Any], expected: bool) -> None:
    provider, sdk = _install(monkeypatch, config=configured)

    provider.acquire("thread-1", user_id="user-1")

    assert sdk.create_calls[0]["secure_access"] is expected
    provider.shutdown()


def test_create_keeps_sdk_default_resources_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sdk = _install(monkeypatch, config={"resource": None, "resource_requests": {}})

    provider.acquire("thread-1", user_id="user-1")

    assert sdk.create_calls[0]["resource"] is None
    assert sdk.create_calls[0]["resource_requests"] is None
    provider.shutdown()


def test_create_forwards_resource_limits_and_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sdk = _install(monkeypatch, config={"resource": {"cpu": 2, "memory": " 4Gi "}, "resource_requests": {" cpu ": 0.5, "memory": "1Gi"}})

    provider.acquire("thread-1", user_id="user-1")

    assert sdk.create_calls[0]["resource"] == {"cpu": "2", "memory": "4Gi"}
    assert sdk.create_calls[0]["resource_requests"] == {"cpu": "0.5", "memory": "1Gi"}
    provider.shutdown()


@pytest.mark.parametrize("name", ["resource", "resource_requests"])
@pytest.mark.parametrize(
    "value",
    [
        "2",
        ["cpu"],
        {"cpu": True},
        {"cpu": None},
        {1: "2"},
        {"": "1"},
        {" ": "1"},
        {"cpu": ""},
        {"cpu": "  "},
        {"cpu": 0},
        {"cpu": -1},
        {"cpu": "0"},
        {"memory": "0Gi"},
        {"memory": "-1Gi"},
        {"cpu": "two"},
        {"cpu": float("nan")},
        {"cpu": float("inf")},
    ],
)
def test_provider_rejects_invalid_resources(monkeypatch: pytest.MonkeyPatch, name: str, value: Any) -> None:
    with pytest.raises(ValueError, match=f"sandbox.{name} must map resource names to positive quantities"):
        _install(monkeypatch, config={name: value})


def test_create_passes_no_volume_without_thread_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sdk = _install(monkeypatch)

    provider.acquire("thread-1", user_id="user-1")

    assert sdk.create_calls[0]["volumes"] is None
    provider.shutdown()


# ── thread_workspace against the real SDK (offline HTTPX transport) ──────────


class _FakeOpenSandboxServer:
    """OpenSandbox lifecycle + execd API behind ``httpx.MockTransport``.

    Each workspace claim is a directory under ``root`` that outlives every
    sandbox, like a PVC. Commands run in a real ``sh`` with ``/mnt/user-data``
    pointed at the mounted claim (or at the sandbox's own directory).
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.sandboxes: dict[str, dict[str, Any]] = {}
        self.requests: list[tuple[str, str]] = []
        self.create_bodies: list[dict[str, Any]] = []
        self.commands: list[str] = []
        # Polls a killed sandbox answers "Stopping" before it is gone (None: never).
        self.stopping_polls: int | None = 0
        self.unlisted: set[str] = set()
        self.fail_status_once: set[str] = set()
        self.transport = httpx.MockTransport(self._handle)
        self._count = 0

    def add_running(self, metadata: dict[str, str]) -> str:
        self._count += 1
        sandbox_id = f"old-{self._count}"
        self.sandboxes[sandbox_id] = {"metadata": metadata, "state": "Running", "data": self.root / sandbox_id, "polls": 0}
        return sandbox_id

    def claim_dir(self, claim: str) -> Path:
        return self.root / "claims" / claim

    @staticmethod
    def _sandbox_json(sandbox_id: str, sandbox: dict[str, Any]) -> dict[str, Any]:
        return {"id": sandbox_id, "status": {"state": sandbox["state"]}, "entrypoint": ["tail"], "createdAt": "2026-11-29T00:00:00Z", "metadata": sandbox["metadata"]}

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, path))
        if request.url.host == "execd.test":
            return self._execd(request)
        parts = path.split("/")
        if request.method == "POST" and path == "/v1/sandboxes":
            body = json.loads(request.read())
            self.create_bodies.append(body)
            self._count += 1
            sandbox_id = f"sbx-{self._count}"
            volumes = body.get("volumes") or []
            data = self.claim_dir(volumes[0]["pvc"]["claimName"]) if volumes else self.root / sandbox_id
            # deleteOnSandboxTermination applies only to a claim this create makes.
            owns_claim = bool(volumes) and not data.exists() and volumes[0]["pvc"]["deleteOnSandboxTermination"]
            data.mkdir(parents=True, exist_ok=True)
            self.sandboxes[sandbox_id] = {"metadata": body.get("metadata") or {}, "state": "Running", "data": data, "polls": 0, "owns_claim": owns_claim}
            return httpx.Response(202, json=self._sandbox_json(sandbox_id, self.sandboxes[sandbox_id]))
        if request.method == "GET" and path == "/v1/sandboxes":
            wanted = dict(item.split("=", 1) for item in request.url.params.get("metadata", "").split("&") if item)
            items = [self._sandbox_json(key, value) for key, value in self.sandboxes.items() if key not in self.unlisted and all(value["metadata"].get(k) == v for k, v in wanted.items())]
            return httpx.Response(200, json={"items": items, "pagination": {"page": 1, "pageSize": 50, "totalItems": len(items), "totalPages": 1, "hasNextPage": False}})
        if len(parts) >= 4 and parts[4:5] == ["endpoints"]:
            return httpx.Response(200, json={"endpoint": "execd.test", "headers": {"x-test-sandbox": parts[3]}})
        sandbox_id = parts[3] if len(parts) > 3 else ""
        if request.method == "GET" and sandbox_id in self.fail_status_once:
            self.fail_status_once.remove(sandbox_id)
            return httpx.Response(503, json={"code": "UNAVAILABLE", "message": "status unavailable"})
        sandbox = self.sandboxes.get(sandbox_id)
        if sandbox is None:
            return httpx.Response(404, json={"code": "NOT_FOUND", "message": "sandbox not found"})
        if request.method == "POST" and parts[4:] == ["renew-expiration"]:
            return httpx.Response(200, json={"expiresAt": "2026-11-30T00:00:00Z"})
        if request.method == "DELETE":
            if sandbox.pop("timeout_delete", False):
                raise httpx.ReadTimeout("sandbox deletion timed out", request=request)
            if sandbox.get("terminate_on_delete"):
                sandbox["state"] = "Terminated"
                return httpx.Response(204)
            if sandbox.get("owns_claim"):
                shutil.rmtree(sandbox["data"])
            sandbox["state"] = "Stopping"
            if self.stopping_polls == 0:
                del self.sandboxes[sandbox_id]
            if sandbox.pop("lose_delete_response", False):
                raise httpx.ReadTimeout("sandbox deletion response lost", request=request)
            return httpx.Response(204)
        if request.method == "GET" and len(parts) == 4:
            if sandbox.get("status_error"):
                return httpx.Response(503, json={"code": "UNAVAILABLE", "message": "status unavailable"})
            if sandbox.pop("status_timeout", False):
                raise httpx.ReadTimeout("status timed out", request=request)
            if sandbox["state"] == "Stopping" and self.stopping_polls is not None:
                sandbox["polls"] += 1
                if sandbox["polls"] > self.stopping_polls:
                    del self.sandboxes[sandbox_id]
                    return httpx.Response(404, json={"code": "NOT_FOUND", "message": "sandbox not found"})
            return httpx.Response(200, json=self._sandbox_json(sandbox_id, sandbox))
        return httpx.Response(404, json={"code": "UNEXPECTED", "message": f"{request.method} {path}"})

    def _execd(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ping":
            return httpx.Response(200)
        sandbox = self.sandboxes[request.headers["x-test-sandbox"]]
        if request.url.path != "/command":
            return httpx.Response(404, json={"code": "UNEXPECTED", "message": request.url.path})
        command = json.loads(request.read())["command"]
        self.commands.append(command)
        if command == "true" and sandbox.pop("fail_ping", False):
            raise httpx.ReadTimeout("health check failed", request=request)
        if command == "true" and sandbox.pop("missing_execd", False):
            return httpx.Response(404, json={"code": "NOT_FOUND", "message": "command endpoint missing"})
        if command.startswith("rm ") and sandbox.pop("fail_rm", False):
            raise httpx.ReadTimeout("upload removal failed", request=request)
        completed = subprocess.run(["sh", "-c", command.replace("/mnt/user-data", str(sandbox["data"]))], capture_output=True, text=True, timeout=30)
        events = [{"type": "stdout", "text": completed.stdout, "timestamp": 1}] if completed.stdout else []
        if completed.returncode == 0:
            events.append({"type": "execution_complete", "timestamp": 2})
        else:
            events.append({"type": "error", "timestamp": 2, "error": {"ename": "CommandExecError", "evalue": str(completed.returncode), "traceback": []}})
        body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


@pytest.fixture
def opensandbox_server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Run the provider on the real SDK against ``_FakeOpenSandboxServer``."""
    pytest.importorskip("opensandbox")
    if shutil.which("sh") is None:
        pytest.skip("POSIX sh required for the fake execd")
    from functools import partial

    from opensandbox.config.connection_sync import ConnectionConfigSync
    from opensandbox.models.execd import RunCommandOpts
    from opensandbox.sync import SandboxSync

    server = _FakeOpenSandboxServer(tmp_path / "server")
    paths = Paths(base_dir=tmp_path / "gateway")
    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: paths)
    monkeypatch.setattr("deerflow.community.opensandbox.provider._HANDOFF_POLL_SECONDS", 0)
    monkeypatch.setattr(OpenSandboxProvider, "_prepare_new_skill_view", lambda *a, **kw: None)
    monkeypatch.setattr(
        "deerflow.community.opensandbox.provider._import_sdk",
        lambda: (SandboxSync, partial(ConnectionConfigSync, transport=server.transport), RunCommandOpts),
    )
    providers: list[OpenSandboxProvider] = []

    def make(config: dict[str, Any] | None = None) -> OpenSandboxProvider:
        settings = {"domain": "opensandbox.test", "protocol": "http", "ready_timeout": 5, **(config or {})}
        monkeypatch.setattr("deerflow.community.opensandbox.provider.get_app_config", lambda: _stub_config(settings))
        provider = OpenSandboxProvider()
        providers.append(provider)
        return provider

    yield types.SimpleNamespace(server=server, paths=paths, make=make)
    for provider in providers:
        provider.shutdown()


def _claim(user_id: str, thread_id: str, prefix: str = "deerflow-ws-") -> str:
    return prefix + derive_sandbox_scope_token(user_id=user_id, thread_id=thread_id)


def test_thread_workspace_create_request_mounts_a_claim_per_user_and_thread(opensandbox_server) -> None:
    provider = opensandbox_server.make({"thread_workspace": {"size": " 2Gi "}})

    provider.acquire("thread-1", user_id="user-1")
    provider.acquire("thread-1", user_id="user-2")
    provider.acquire(None)

    first, second, unscoped = opensandbox_server.server.create_bodies
    assert first["volumes"] == [
        {
            "name": "user-data",
            "pvc": {"claimName": _claim("user-1", "thread-1"), "createIfNotExists": True, "deleteOnSandboxTermination": False, "storageClass": None, "storage": "2Gi", "accessModes": ["ReadWriteOnce"]},
            "mountPath": "/mnt/user-data",
            "readOnly": False,
        }
    ]
    assert first["metadata"]["deer_flow_workspace"] == _claim("user-1", "thread-1")
    # Another user's thread with the same id never shares the claim.
    assert second["volumes"][0]["pvc"]["claimName"] == _claim("user-2", "thread-1")
    # A sandbox without a thread keeps no workspace.
    assert "volumes" not in unscoped and "deer_flow_workspace" not in unscoped["metadata"]


def test_thread_workspace_create_request_honors_storage_class_and_claim_prefix(opensandbox_server) -> None:
    provider = opensandbox_server.make({"thread_workspace": {"size": "5Gi", "storage_class": "fast", "claim_prefix": "dfws-"}})

    provider.acquire("thread-1", user_id="user-1")

    pvc = opensandbox_server.server.create_bodies[0]["volumes"][0]["pvc"]
    assert (pvc["claimName"], pvc["storage"], pvc["storageClass"]) == (_claim("user-1", "thread-1", "dfws-"), "5Gi", "fast")


def test_thread_workspace_create_request_has_no_volume_when_off(opensandbox_server) -> None:
    provider = opensandbox_server.make()

    provider.acquire("thread-1", user_id="user-1")

    body = opensandbox_server.server.create_bodies[0]
    assert "volumes" not in body and "deer_flow_workspace" not in body["metadata"]
    assert ("GET", "/v1/sandboxes") not in opensandbox_server.server.requests


def test_thread_workspace_hands_off_the_claim_from_an_earlier_process(opensandbox_server) -> None:
    server = opensandbox_server.server
    claim = _claim("user-1", "thread-1")
    stale = server.add_running({"deer_flow_workspace": claim})
    other = server.add_running({"deer_flow_workspace": _claim("user-2", "thread-1")})
    server.stopping_polls = 2
    provider = opensandbox_server.make({"thread_workspace": {"size": "2Gi"}})

    provider.acquire("thread-1", user_id="user-1")

    kill = server.requests.index(("DELETE", f"/v1/sandboxes/{stale}"))
    gone = max(i for i, request in enumerate(server.requests) if request == ("GET", f"/v1/sandboxes/{stale}"))
    create = server.requests.index(("POST", "/v1/sandboxes"))
    assert kill < gone < create
    assert stale not in server.sandboxes
    # A sandbox holding another scope's claim is left alone.
    assert server.sandboxes[other]["state"] == "Running"


def _evict_with_delete_timeout(provider: OpenSandboxProvider, server: _FakeOpenSandboxServer, thread_id: str = "thread-1") -> str:
    sandbox_id = provider.acquire(thread_id, user_id="user-1")
    remote_id = provider._sandboxes[sandbox_id].remote_id
    provider.release(sandbox_id)
    server.sandboxes[remote_id]["timeout_delete"] = True

    assert provider._evict_oldest_warm() == sandbox_id
    assert server.requests.count(("DELETE", f"/v1/sandboxes/{remote_id}")) == 1
    assert remote_id in provider._pending_deletions[sandbox_id].values()
    return remote_id


@pytest.mark.parametrize("confirmation", ["poll-404", "poll-terminated", "list-terminated"])
def test_thread_workspace_handoff_frees_the_evicted_slot(opensandbox_server, confirmation: str) -> None:
    server = opensandbox_server.server
    provider = opensandbox_server.make({"thread_workspace": {"size": "2Gi"}, "replicas": 2, "sandbox_timeout": 0})
    old = _evict_with_delete_timeout(provider, server)
    assert provider._replica_count() == (2, 1)
    if confirmation == "list-terminated":
        server.sandboxes[old]["state"] = "Terminated"
    elif confirmation == "poll-terminated":
        server.sandboxes[old]["terminate_on_delete"] = True

    server.requests.clear()
    sandbox_id = provider.acquire("thread-1", user_id="user-1")
    replacement = provider._sandboxes[sandbox_id].remote_id
    if confirmation == "list-terminated":
        assert ("DELETE", f"/v1/sandboxes/{old}") not in server.requests
    else:
        assert ("GET", f"/v1/sandboxes/{old}") in server.requests
    if confirmation == "poll-404":
        assert old not in server.sandboxes
    else:
        assert server.sandboxes[old]["state"] == "Terminated"
    assert {key for key, sandbox in server.sandboxes.items() if sandbox["state"] == "Running"} == {replacement}
    after_handoff = provider._replica_count()

    provider.release(sandbox_id)
    provider.acquire("thread-2", user_id="user-1")
    assert replacement in server.sandboxes
    assert after_handoff == (2, 1)
    assert provider._retiring == {} and provider._pending_deletions == {}
    assert provider._replica_count() == (2, 2)


@contextmanager
def _paused_warm_eviction(provider: OpenSandboxProvider, server: _FakeOpenSandboxServer, remote_id: str, *, idle: bool = False, timeout: bool = False, replace: Callable[[], None] | None = None):
    """Hold only the first DELETE so a concurrent handoff can reach the same remote."""
    path = f"/v1/sandboxes/{remote_id}"
    started, resume, timed_out = threading.Event(), threading.Event(), threading.Event()
    responses: list[tuple[str, int]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path != path:
            return server._handle(request)
        if request.method == "DELETE" and not started.is_set():
            started.set()
            assert resume.wait(timeout=10)
            if timeout:
                timed_out.set()
                raise httpx.ReadTimeout("late eviction timeout", request=request)
        response = server._handle(request)
        responses.append((request.method, response.status_code))
        return response

    with pytest.MonkeyPatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(server.transport, "handler", handle)
        if replace is not None:
            eviction = pool.submit(replace)
        elif idle:
            now = time.monotonic() + 10
            patch.setattr("deerflow.sandbox.warm_pool.time", types.SimpleNamespace(monotonic=lambda: now))
            eviction = pool.submit(provider._reap_expired_warm, idle_timeout=5)
        else:
            eviction = pool.submit(provider._evict_oldest_warm)
        try:
            assert started.wait(timeout=5)
            yield responses
            assert not eviction.done() and not timed_out.is_set()
        finally:
            resume.set()
            eviction.result(timeout=5)
        assert timed_out.is_set() == timeout


@pytest.mark.parametrize("policy", ["wait", "reject"])
def test_thread_workspace_handoff_precedes_eviction_timeout(opensandbox_server, policy: str, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=OpenSandboxProvider.__module__)
    server = opensandbox_server.server
    provider = opensandbox_server.make({"thread_workspace": {"size": "2Gi"}, "replicas": 2, "sandbox_timeout": 0, "overflow_policy": policy})
    sandbox_id = provider.acquire("thread-1", user_id="user-1")
    old = provider._sandboxes[sandbox_id].remote_id
    provider.release(sandbox_id)

    with _paused_warm_eviction(provider, server, old, idle=policy == "reject", timeout=True) as responses:
        assert provider._replica_count() == (2, 1)
        (key,) = provider._retiring
        in_flight = provider._pending_deletions.get(sandbox_id, {}).copy()
        assert provider.acquire("thread-1", user_id="user-1") == sandbox_id
        assert responses == [("DELETE", 204), ("GET", 404)]
        replacement = provider._sandboxes[sandbox_id].remote_id
        assert set(server.sandboxes) == {replacement}
        after_handoff = provider._replica_count()

    after_timeout = provider._replica_count()
    if policy == "wait":
        provider.release(sandbox_id)
    other = provider.acquire("thread-2", user_id="user-1")
    assert set(server.sandboxes) == {replacement, provider._sandboxes[other].remote_id}
    assert in_flight == {key: old}
    assert after_handoff == after_timeout == (2, 1)
    logs = [record.getMessage() for record in caplog.records if record.name == OpenSandboxProvider.__module__ and "SandboxTimeoutException" in record.getMessage()]
    assert len(logs) == 1 and sandbox_id in logs[0] and "late eviction timeout" not in logs[0]
    assert provider._retiring == {} and provider._pending_deletions == {}
    assert provider._replica_count() == (2, 2)
    if policy == "reject":
        with pytest.raises(SandboxCapacityExceededError) as caught:
            provider.acquire("thread-3", user_id="user-1")
        assert caught.value.active == 2 and caught.value.transitioning == 0
        assert len(server.create_bodies) == 3


@pytest.mark.parametrize("policy", ["wait", "reject"])
@pytest.mark.parametrize("timeout", [False, True])
def test_shutdown_during_eviction_prevents_replacement(opensandbox_server, policy: str, timeout: bool) -> None:
    server = opensandbox_server.server
    provider = opensandbox_server.make({"replicas": 1, "overflow_policy": policy, "sandbox_timeout": 0})
    sandbox_id = provider.acquire("thread-1", user_id="user-1")
    old = provider._sandboxes[sandbox_id].remote_id
    provider.release(sandbox_id)

    def replace() -> None:
        with pytest.raises(RuntimeError, match="shut down"):
            provider.acquire("thread-2", user_id="user-1")

    with _paused_warm_eviction(provider, server, old, timeout=timeout, replace=replace) as responses:
        provider.shutdown()
        assert responses == []
        assert list(provider._pending_deletions[sandbox_id].values()) == [old]
        assert bool(provider._reserved_creates) == (policy == "reject")

    provider.shutdown()
    assert len(server.create_bodies) == 1
    assert [status for method, status in responses if method == "DELETE"] == [204]
    assert not server.sandboxes and not provider._reserved_creates
    assert provider._replica_count() == (1, 0)
    assert provider._retiring == {} and provider._pending_deletions == {}


def _thread_delete_client(paths: Paths, provider: OpenSandboxProvider, monkeypatch: pytest.MonkeyPatch):
    from _router_auth_helpers import make_authed_test_app
    from fastapi.testclient import TestClient

    from app.gateway.auth.models import User
    from app.gateway.routers import threads
    from deerflow.runtime import RunManager

    owner = User(email="thread-owner@example.com", password_hash="x")
    user_id = str(owner.id)
    app = make_authed_test_app(user_factory=lambda: owner, bind_current_user=True)
    app.state.run_manager = RunManager()
    app.include_router(threads.router)
    monkeypatch.setattr(threads, "get_paths", lambda: paths)
    monkeypatch.setattr("deerflow.sandbox.sandbox_provider.get_initialized_sandbox_provider", lambda: provider)
    note = paths.sandbox_work_dir("thread-1", user_id=user_id) / "notes.txt"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("keep until purged", encoding="utf-8")
    return TestClient(app), user_id, note


@pytest.mark.parametrize("policy", ["wait", "reject"])
@pytest.mark.parametrize("timeout", [False, True])
def test_thread_delete_retries_after_in_flight_eviction(opensandbox_server, monkeypatch: pytest.MonkeyPatch, policy: str, timeout: bool) -> None:
    server = opensandbox_server.server
    provider = opensandbox_server.make({"replicas": 1, "overflow_policy": policy, "sandbox_timeout": 0})
    client, user_id, note = _thread_delete_client(opensandbox_server.paths, provider, monkeypatch)
    sandbox_id = provider.acquire("thread-1", user_id=user_id)
    old = provider._sandboxes[sandbox_id].remote_id
    provider.release(sandbox_id)

    def replace() -> None:
        if timeout and policy == "reject":
            with pytest.raises(SandboxCapacityExceededError):
                provider.acquire("thread-2", user_id=user_id)
        else:
            provider.acquire("thread-2", user_id=user_id)

    with client:
        with _paused_warm_eviction(provider, server, old, timeout=timeout, replace=replace) as responses:
            response = client.delete("/api/threads/thread-1")
            assert response.status_code == 503, response.text
            assert note.read_text(encoding="utf-8") == "keep until purged"
            assert responses == [] and server.sandboxes[old]["state"] == "Running"
        assert (old in server.sandboxes) == timeout
        assert (sandbox_id in provider._pending_deletions) == timeout
        assert client.delete("/api/threads/thread-1").status_code == 200
    assert not note.exists() and old not in server.sandboxes
    assert [status for method, status in responses if method == "DELETE"] == ([] if timeout else [204])
    assert server.requests.count(("DELETE", f"/v1/sandboxes/{old}")) == 1
    assert provider._retiring == {} and provider._pending_deletions == {}


@pytest.mark.parametrize("operation", ["thread-deletion", "warm-eviction", "manager-retry"])
@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        ("success", ["DELETE", 204]),
        ("not-found", ["DELETE", 404]),
        ("timeout", ["DELETE", "timeout", "DELETE", 204]),
        ("lost-response", ["DELETE", "timeout", "DELETE", 404]),
    ],
)
def test_shutdown_during_remote_deletion(opensandbox_server, monkeypatch: pytest.MonkeyPatch, operation: str, outcome: str, expected: list[str | int]) -> None:
    from opensandbox.exceptions import SandboxTimeoutException

    server = opensandbox_server.server
    provider = opensandbox_server.make({"sandbox_timeout": 0})
    sandbox_id = provider.acquire("thread-1", user_id="user-1")
    remote_id = provider._sandboxes[sandbox_id].remote_id
    if operation == "manager-retry":
        server.sandboxes[remote_id]["timeout_delete"] = True
        with pytest.raises(SandboxTimeoutException):
            provider.delete_thread_storage("thread-1", user_id="user-1")
        assert server.requests.count(("DELETE", f"/v1/sandboxes/{remote_id}")) == 1

    started, resume = threading.Event(), threading.Event()
    events: list[str | int] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method != "DELETE" or request.url.path != f"/v1/sandboxes/{remote_id}":
            return server._handle(request)
        events.append("DELETE")
        if not started.is_set():
            started.set()
            assert resume.wait(timeout=10)
            if outcome == "not-found":
                del server.sandboxes[remote_id]
            if outcome in ("timeout", "lost-response"):
                if outcome == "lost-response":
                    server._handle(request)
                events.append("timeout")
                raise httpx.ReadTimeout("initial DELETE timed out", request=request)
        response = server._handle(request)
        events.append(response.status_code)
        return response

    monkeypatch.setattr(server.transport, "handler", handle)
    with ThreadPoolExecutor(max_workers=2) as pool:
        if operation != "warm-eviction":
            deletion = pool.submit(provider.delete_thread_storage, "thread-1", user_id="user-1")
        else:
            provider.release(sandbox_id)
            deletion = pool.submit(provider._evict_oldest_warm)
        try:
            assert started.wait(timeout=5)
            pool.submit(provider.shutdown).result(timeout=5)
            assert not deletion.done() and events == ["DELETE"]
            pending = provider._pending_deletions.get(sandbox_id, {}).copy()
        finally:
            resume.set()
        if operation != "warm-eviction" and outcome in ("timeout", "lost-response"):
            with pytest.raises(SandboxTimeoutException):
                deletion.result(timeout=5)
        else:
            deletion.result(timeout=5)

    assert remote_id not in server.sandboxes
    assert events == expected
    assert list(pending.values()) == [remote_id]
    assert provider._retiring == {} and provider._pending_deletions == {}
    assert provider._replica_count()[1] == 0
    provider.shutdown()
    assert events == expected


@pytest.mark.parametrize("lifetime", [0, 14400])
@pytest.mark.parametrize("terminal", ["404", "Terminated"])
def test_full_capacity_rechecks_failed_confirmation_on_retry(opensandbox_server, lifetime: int, terminal: str) -> None:
    server = opensandbox_server.server
    provider = opensandbox_server.make({"replicas": 1, "overflow_policy": "reject", "sandbox_timeout": lifetime})
    a = provider.acquire("a", user_id="u")
    old = provider._sandboxes[a].remote_id
    provider.release(a)
    server.sandboxes[old]["terminate_on_delete"] = terminal == "Terminated"
    server.fail_status_once.add(old)
    server.requests.clear()
    with pytest.raises(SandboxCapacityExceededError):
        provider.acquire("b", user_id="u")
    assert not server.fail_status_once and not provider._reserved_creates
    assert server.sandboxes.get(old, {}).get("state", "404") == terminal
    assert list(provider._pending_deletions[a].values()) == [old]
    assert provider._replica_count() == (1, 1)

    provider.acquire("b", user_id="u")
    path = f"/v1/sandboxes/{old}"
    assert server.requests[:4] == [("DELETE", path), ("GET", path), ("GET", path), ("POST", "/v1/sandboxes")]
    assert not provider._retiring and not provider._pending_deletions
    assert provider._replica_count() == (1, 1)


@pytest.mark.parametrize("race", ["last-slot", "expired-generation", "shutdown"])
def test_late_capacity_probe_rechecks_current_generation(opensandbox_server, monkeypatch: pytest.MonkeyPatch, race: str) -> None:
    server = opensandbox_server.server
    provider = opensandbox_server.make({"replicas": 1, "overflow_policy": "reject", "sandbox_timeout": 60 if race == "expired-generation" else 0})
    now = 100.0
    monkeypatch.setattr("deerflow.community.opensandbox.provider.time", types.SimpleNamespace(monotonic=lambda: now))
    old = _evict_with_delete_timeout(provider, server)
    del server.sandboxes[old]
    started, resume = threading.Event(), threading.Event()

    def handle(request: httpx.Request) -> httpx.Response:
        response = server._handle(request)
        if request.method == "GET" and request.url.path == f"/v1/sandboxes/{old}" and not started.is_set():
            assert response.status_code == 404
            started.set()
            assert resume.wait(timeout=10)
        return response

    monkeypatch.setattr(server.transport, "handler", handle)
    with ThreadPoolExecutor(max_workers=2) as pool:
        late = pool.submit(provider.acquire, "late", user_id="user-1")
        try:
            assert started.wait(timeout=5)
            if race == "shutdown":
                pool.submit(provider.shutdown).result(timeout=5)
            elif race == "expired-generation":
                now += 61
                replacement = pool.submit(_evict_with_delete_timeout, provider, server).result(timeout=5)
            else:
                winner = pool.submit(provider.acquire, "winner", user_id="user-1").result(timeout=5)
            assert not late.done()
        finally:
            resume.set()
        if race == "shutdown":
            with pytest.raises(RuntimeError, match="shut down"):
                late.result(timeout=5)
            assert len(server.create_bodies) == 1 and not server.sandboxes
        else:
            with pytest.raises(SandboxCapacityExceededError):
                late.result(timeout=5)
            assert len(server.create_bodies) == 2 and provider._replica_count() == (1, 1)
            if race == "expired-generation":
                scope = provider._sandbox_id("thread-1", "user-1")
                assert list(provider._pending_deletions[scope].values()) == [replacement]
                assert list(provider._retiring.values()) == [now + 60]
            else:
                assert set(server.sandboxes) == {provider._sandboxes[winner].remote_id}
                assert not provider._pending_deletions and not provider._retiring
        assert not provider._reserved_creates


@pytest.mark.parametrize("stage", ["bootstrap", "bootstrap-503", "projection"])
@pytest.mark.parametrize("workspace", [False, True])
def test_failed_setup_keeps_the_hard_cap_until_cleanup(opensandbox_server, monkeypatch: pytest.MonkeyPatch, stage: str, workspace: bool) -> None:
    from opensandbox.exceptions import SandboxTimeoutException

    server = opensandbox_server.server
    provider = opensandbox_server.make({"replicas": 1, "overflow_policy": "reject", "sandbox_timeout": 0, "thread_workspace": {"size": "2Gi"} if workspace else None})
    server.stopping_polls = 0 if stage == "bootstrap-503" else 2
    failed = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/command" and not failed:
            failed.append(request.headers["x-test-sandbox"])
            if stage == "bootstrap-503":
                server.fail_status_once.add(failed[0])
            raise httpx.ReadTimeout("bootstrap command timed out", request=request)
        return server._handle(request)

    def prepare(sandbox, **kwargs) -> None:
        if not failed:
            failed.append(sandbox.remote_id)
            raise _SkillUploadError("skill projection failed")

    if stage != "projection":
        monkeypatch.setattr(server.transport, "handler", handle)
    else:
        monkeypatch.setattr(provider, "_prepare_new_skill_view", prepare)
    with pytest.raises(_SkillUploadError if stage == "projection" else SandboxTimeoutException):
        provider.acquire("a", user_id="u")
    (old,) = failed
    assert not provider._reserved_creates and not server.fail_status_once
    assert provider._replica_count() == (1, int(stage == "bootstrap-503"))
    b = provider.acquire("b", user_id="u")
    assert set(server.sandboxes) == {provider._sandboxes[b].remote_id}
    before_create = server.requests[: server.requests.index(("POST", "/v1/sandboxes"), server.requests.index(("DELETE", f"/v1/sandboxes/{old}")))]
    assert [method for method, target in before_create if target == f"/v1/sandboxes/{old}"] == ["DELETE"] + ["GET"] * (2 if stage == "bootstrap-503" else 3)


@pytest.mark.parametrize("entry", ["direct", "idle", "health", "terminal-ping", "upload", "thread-deletion"])
@pytest.mark.parametrize("workspace", [False, True])
def test_reject_policy_confirms_all_warm_retirements(opensandbox_server, monkeypatch: pytest.MonkeyPatch, entry: str, workspace: bool) -> None:
    server = opensandbox_server.server
    provider = opensandbox_server.make({"replicas": 1, "overflow_policy": "reject", "sandbox_timeout": 0, "thread_workspace": {"size": "2Gi"} if workspace else None})
    a = provider.acquire("a", user_id="u")
    old = provider._sandboxes[a].remote_id
    provider.release(a)
    server.requests.clear()
    server.stopping_polls = 2
    if entry == "idle":
        now = time.monotonic() + 10
        monkeypatch.setattr("deerflow.sandbox.warm_pool.time", types.SimpleNamespace(monotonic=lambda: now))
        provider._reap_expired_warm(idle_timeout=5)
        assert a not in provider._warm_pool
    elif entry == "health":
        server.sandboxes[old]["fail_ping"] = True
    elif entry == "terminal-ping":
        server.sandboxes[old]["missing_execd"] = True
    elif entry == "upload":
        server.sandboxes[old]["fail_rm"] = True
        provider.delete_thread_upload("a", "file.txt", user_id="u")
        assert a not in provider._warm_pool
    elif entry == "thread-deletion":
        provider.delete_thread_storage("a", user_id="u")

    replacement = provider.acquire("a" if entry in ("health", "terminal-ping") else "b", user_id="u")
    assert set(server.sandboxes) == {provider._sandboxes[replacement].remote_id}
    path = f"/v1/sandboxes/{old}"
    before_create = server.requests[: server.requests.index(("POST", "/v1/sandboxes"))]
    assert [method for method, target in before_create if target == path] == ["DELETE", "GET", "GET", "GET"]
    assert provider._replica_count() == (1, 1)
    assert not provider._retiring and not provider._pending_deletions


def test_reject_policy_waits_for_direct_eviction_before_create(opensandbox_server, monkeypatch: pytest.MonkeyPatch) -> None:
    server = opensandbox_server.server
    provider = opensandbox_server.make({"replicas": 1, "overflow_policy": "reject", "sandbox_timeout": 0})
    a = provider.acquire("a", user_id="u")
    old = provider._sandboxes[a].remote_id
    provider.release(a)
    server.stopping_polls = 2
    server.requests.clear()
    path = f"/v1/sandboxes/{old}"
    stopping, resume = threading.Event(), threading.Event()

    def handle(request: httpx.Request) -> httpx.Response:
        response = server._handle(request)
        if request.method == "GET" and request.url.path == path and response.status_code == 200:
            stopping.set()
            assert resume.wait(timeout=10)
        return response

    monkeypatch.setattr(server.transport, "handler", handle)
    with ThreadPoolExecutor(max_workers=1) as pool:
        replacement = pool.submit(provider.acquire, "b", user_id="u")
        try:
            assert stopping.wait(timeout=5), server.requests
            assert not replacement.done() and len(server.create_bodies) == 1
            assert server.sandboxes[old]["state"] == "Stopping"
            assert list(provider._pending_deletions[a].values()) == [old]
            with pytest.raises(SandboxCapacityExceededError) as busy:
                provider.acquire("c", user_id="u")
            assert busy.value.transitioning == busy.value.reserved == 1
        finally:
            resume.set()
        b = replacement.result(timeout=5)

    assert server.requests[:5] == [("DELETE", path), ("GET", path), ("GET", path), ("GET", path), ("POST", "/v1/sandboxes")]
    assert set(server.sandboxes) == {provider._sandboxes[b].remote_id}
    assert not provider._reserved_creates and not provider._retiring and not provider._pending_deletions
    assert provider._replica_count() == (1, 1)


@pytest.mark.parametrize("outcome", ["stopping", "timeout", "503"])
def test_reject_policy_retains_unconfirmed_direct_eviction(opensandbox_server, monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
    server = opensandbox_server.server
    provider = opensandbox_server.make({"replicas": 1, "overflow_policy": "reject", "sandbox_timeout": 0, "ready_timeout": 1})
    a = provider.acquire("a", user_id="u")
    old = provider._sandboxes[a].remote_id
    provider.release(a)
    server.stopping_polls = None
    server.sandboxes[old].update(status_error=outcome == "503", status_timeout=outcome == "timeout")
    now = 100.0

    def advance(seconds: float) -> None:
        nonlocal now
        assert now == 100.0
        now += seconds

    monkeypatch.setattr("deerflow.community.opensandbox.provider.time", types.SimpleNamespace(monotonic=lambda: now, sleep=advance))
    monkeypatch.setattr("deerflow.community.opensandbox.provider._HANDOFF_POLL_SECONDS", 1.0)
    server.requests.clear()
    for thread_id in ("b", "c"):
        with pytest.raises(SandboxCapacityExceededError) as busy:
            provider.acquire(thread_id, user_id="u")
        assert busy.value.transitioning == 1 and not provider._reserved_creates
    path = f"/v1/sandboxes/{old}"
    # The second acquire probes once more, without repeating the DELETE.
    assert server.requests == [("DELETE", path)] + [("GET", path)] * (3 if outcome == "stopping" else 2)
    assert server.sandboxes[old]["state"] == "Stopping"
    assert list(provider._pending_deletions[a].values()) == [old]
    assert provider._replica_count() == (1, 1)
    server.stopping_polls = 0
    provider.delete_thread_storage("a", user_id="u")
    assert provider._replica_count() == (1, 0) and not provider._pending_deletions


@pytest.mark.parametrize("operation", ["wait", "thread-deletion"])
def test_direct_delete_does_not_poll_outside_hard_cap_eviction(opensandbox_server, operation: str) -> None:
    server = opensandbox_server.server
    provider = opensandbox_server.make({"replicas": 1, "overflow_policy": "wait", "sandbox_timeout": 0})
    a = provider.acquire("a", user_id="u")
    old = provider._sandboxes[a].remote_id
    provider.release(a)
    server.requests.clear()
    if operation == "wait":
        provider.acquire("b", user_id="u")
    else:
        provider.delete_thread_storage("a", user_id="u")
    assert [(method, path) for method, path in server.requests if path == f"/v1/sandboxes/{old}"] == [("DELETE", f"/v1/sandboxes/{old}")]


@pytest.mark.parametrize("workspace", [False, True])
@pytest.mark.parametrize(("method", "error", "expected"), [("GET", 503, 503), ("GET", "timeout", 503), ("GET", 401, 500), ("DELETE", 503, 500), ("DELETE", "timeout", 500)])
def test_gateway_distinguishes_pending_confirmation_from_failed_delete(opensandbox_server, monkeypatch: pytest.MonkeyPatch, workspace: bool, method: str, error: int | str, expected: int) -> None:
    server = opensandbox_server.server
    provider = opensandbox_server.make({"replicas": 1, "overflow_policy": "reject", "sandbox_timeout": 0, "thread_workspace": {"size": "2Gi"} if workspace else None})
    client, user_id, note = _thread_delete_client(opensandbox_server.paths, provider, monkeypatch)
    a = provider.acquire("thread-1", user_id=user_id)
    old = provider._sandboxes[a].remote_id
    provider.release(a)
    injected = False

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal injected
        if not injected and request.method == method and request.url.path == f"/v1/sandboxes/{old}":
            injected = True
            if error == "timeout":
                raise httpx.ReadTimeout("lost response", request=request)
            return httpx.Response(error, json={"code": "ERROR", "message": "request failed"})
        return server._handle(request)

    monkeypatch.setattr(server.transport, "handler", handle)
    with client:
        response = client.delete("/api/threads/thread-1")
        assert injected and response.status_code == expected
        assert note.exists() and (old in server.sandboxes) == (method == "DELETE")
        assert provider._replica_count() == (1, 1) and list(provider._pending_deletions[a].values()) == [old]
        assert client.delete("/api/threads/thread-1").status_code == 200
    assert not note.exists() and not server.sandboxes and not provider._pending_deletions


@pytest.mark.parametrize("mode", ["no-workspace", "workspace", "cold-workspace"])
def test_thread_delete_keeps_local_files_until_hard_cap_purge_is_confirmed(opensandbox_server, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    server = opensandbox_server.server
    provider = opensandbox_server.make({"replicas": 1, "overflow_policy": "reject", "sandbox_timeout": 0, "ready_timeout": 1, "thread_workspace": {"size": "2Gi"} if mode != "no-workspace" else None})
    client, user_id, note = _thread_delete_client(opensandbox_server.paths, provider, monkeypatch)
    if mode != "cold-workspace":
        provider.release(provider.acquire("thread-1", user_id=user_id))
    server.stopping_polls = None
    now = 100.0

    def advance(seconds: float) -> None:
        nonlocal now
        assert now == 100.0
        now += seconds

    monkeypatch.setattr("deerflow.community.opensandbox.provider.time", types.SimpleNamespace(monotonic=lambda: now, sleep=advance))
    monkeypatch.setattr("deerflow.community.opensandbox.provider._HANDOFF_POLL_SECONDS", 1.0)
    with client:
        response = client.delete("/api/threads/thread-1")
        assert response.status_code == 503, response.text
        (old,) = server.sandboxes
        a = provider._sandbox_id("thread-1", user_id)
        assert now == 101.0 and server.sandboxes[old]["state"] == "Stopping"
        assert note.exists() and list(provider._pending_deletions[a].values()) == [old]
        with pytest.raises(SandboxCapacityExceededError):
            provider.acquire("b", user_id=user_id)
        assert len(server.create_bodies) == 1
        server.stopping_polls = 0
        assert client.delete("/api/threads/thread-1").status_code == 200
    assert not note.exists() and not server.sandboxes
    if mode != "no-workspace":
        assert server.requests.count(("DELETE", f"/v1/sandboxes/{old}")) == 1
    assert provider._replica_count() == (1, 0) and not provider._pending_deletions


@pytest.mark.parametrize("unlisted", [False, True])
def test_full_capacity_allows_only_matching_workspace_handoff(opensandbox_server, unlisted: bool) -> None:
    server = opensandbox_server.server
    provider = opensandbox_server.make({"replicas": 1, "overflow_policy": "reject", "sandbox_timeout": 0, "thread_workspace": {"size": "2Gi"}})
    old = _evict_with_delete_timeout(provider, server)
    if unlisted:
        server.unlisted.add(old)
    path = f"/v1/sandboxes/{old}"
    server.requests.clear()
    with pytest.raises(SandboxCapacityExceededError):
        provider.acquire("thread-1", user_id="other-user")
    assert server.requests == [("GET", path)]
    assert server.sandboxes[old]["state"] == "Running"
    server.stopping_polls = 2
    a = provider.acquire("thread-1", user_id="user-1")
    assert set(server.sandboxes) == {provider._sandboxes[a].remote_id}
    before_create = server.requests[: server.requests.index(("POST", "/v1/sandboxes"))]
    assert before_create.count(("DELETE", path)) == 1
    assert before_create.count(("GET", path)) >= 4
    assert not provider._reserved_creates and not provider._retiring and not provider._pending_deletions


@pytest.mark.parametrize("outcome", ["stopping", "timeout", "503", "terminated", "404"])
def test_manager_retry_requires_confirmed_termination(opensandbox_server, monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
    from opensandbox.exceptions import SandboxApiException, SandboxTimeoutException

    server = opensandbox_server.server
    provider = opensandbox_server.make({"replicas": 1, "overflow_policy": "reject", "sandbox_timeout": 0 if outcome == "stopping" else 60, "ready_timeout": 3})
    now = 100.0

    def advance(seconds: float) -> None:
        nonlocal now
        assert seconds > 0 and now < 113
        now += seconds

    monkeypatch.setattr("deerflow.community.opensandbox.provider.time", types.SimpleNamespace(monotonic=lambda: now, sleep=advance))
    monkeypatch.setattr("deerflow.community.opensandbox.provider._HANDOFF_POLL_SECONDS", 1.0)
    old = _evict_with_delete_timeout(provider, server)
    expiry = provider._retiring.copy()
    now = 110.0
    server.stopping_polls = 2 if outcome == "404" else None
    if outcome == "terminated":
        server.sandboxes[old]["terminate_on_delete"] = True
    elif outcome == "timeout":
        server.sandboxes[old]["status_timeout"] = True
    elif outcome == "503":
        server.sandboxes[old]["status_error"] = True

    server.requests.clear()
    path = f"/v1/sandboxes/{old}"
    if outcome in ("terminated", "404"):
        provider.delete_thread_storage("thread-1", user_id="user-1")
        assert server.requests == [("DELETE", path)] + [("GET", path)] * (3 if outcome == "404" else 1)
    else:
        with pytest.raises(SandboxCapacityExceededError) as pending:
            provider.delete_thread_storage("thread-1", user_id="user-1")
        assert server.requests[:2] == [("DELETE", path), ("GET", path)]
        if outcome == "stopping":
            assert now == 113.0
        else:
            assert isinstance(pending.value.__cause__, SandboxTimeoutException if outcome == "timeout" else SandboxApiException)
        assert server.sandboxes[old]["state"] == "Stopping"
        assert provider._retiring == expiry
        assert list(provider._pending_deletions[provider._sandbox_id("thread-1", "user-1")].values()) == [old]
        with pytest.raises(SandboxCapacityExceededError) as caught:
            provider.acquire("thread-2", user_id="user-1")
        assert caught.value.transitioning == 1 and len(server.create_bodies) == 1
        server.stopping_polls = 0
        provider.delete_thread_storage("thread-1", user_id="user-1")
        assert old not in server.sandboxes

    assert provider._retiring == {} and provider._pending_deletions == {}
    assert provider._replica_count() == (1, 0)
    provider.acquire("thread-2", user_id="user-1")
    assert len(server.create_bodies) == 2


def test_failed_manager_retry_keeps_original_expiry(opensandbox_server, monkeypatch: pytest.MonkeyPatch) -> None:
    from opensandbox.exceptions import SandboxTimeoutException

    server = opensandbox_server.server
    provider = opensandbox_server.make({"sandbox_timeout": 60})
    sandbox_id = provider.acquire("thread-1", user_id="user-1")
    remote_id = provider._sandboxes[sandbox_id].remote_id
    now = 100.0
    monkeypatch.setattr("deerflow.community.opensandbox.provider.time", types.SimpleNamespace(monotonic=lambda: now))
    for now in (100, 130):
        server.sandboxes[remote_id]["timeout_delete"] = True
        with pytest.raises(SandboxTimeoutException):
            provider.delete_thread_storage("thread-1", user_id="user-1")
        assert provider._replica_count()[1] == 1
    assert server.requests.count(("DELETE", f"/v1/sandboxes/{remote_id}")) == 2
    now = 160
    assert provider._replica_count()[1] == 0
    assert provider._pending_deletions == {}


@pytest.mark.parametrize("failure", ["timeout_delete", "lose_delete_response"])
def test_workspace_handoff_precedes_soft_cap_eviction(opensandbox_server, failure: str) -> None:
    server = opensandbox_server.server
    provider = opensandbox_server.make({"thread_workspace": {"size": "2Gi"}, "replicas": 2, "sandbox_timeout": 0})
    a = provider.acquire("a", user_id="user-1")
    b = provider.acquire("b", user_id="user-1")
    old_a = provider._sandboxes[a].remote_id
    healthy_b = provider._sandboxes[b].remote_id
    provider.release(a)
    server.sandboxes[old_a][failure] = True
    provider.acquire("c", user_id="user-1")
    assert (old_a in server.sandboxes) == (failure == "timeout_delete")
    assert server.requests.count(("DELETE", f"/v1/sandboxes/{old_a}")) == 1
    assert list(provider._pending_deletions[a].values()) == [old_a]

    provider.delete_thread_storage("c", user_id="user-1")
    provider.release(b)
    assert b in provider._warm_pool and provider._replica_count() == (2, 2)
    server.requests.clear()
    assert provider.acquire("a", user_id="user-1") == a
    new_a = provider._sandboxes[a].remote_id
    assert set(server.sandboxes) == {healthy_b, new_a}
    assert ("GET", f"/v1/sandboxes/{old_a}") in server.requests
    if failure == "lose_delete_response":
        assert ("DELETE", f"/v1/sandboxes/{old_a}") not in server.requests
    assert ("DELETE", f"/v1/sandboxes/{healthy_b}") not in server.requests
    assert provider._retiring == {} and provider._pending_deletions == {}
    assert provider._replica_count() == (2, 2)
    assert provider.acquire("b", user_id="user-1") == b
    assert provider._sandboxes[b].remote_id == healthy_b
    assert len(server.create_bodies) == 4


def test_transient_claim_poll_failure_blocks_create_until_retry(opensandbox_server) -> None:
    from opensandbox.exceptions import SandboxApiException

    server = opensandbox_server.server
    provider = opensandbox_server.make({"thread_workspace": {"size": "2Gi"}, "sandbox_timeout": 0})
    old = _evict_with_delete_timeout(provider, server)
    server.fail_status_once.add(old)
    server.stopping_polls = 2
    with pytest.raises(SandboxCapacityExceededError) as pending:
        provider.acquire("thread-1", user_id="user-1")
    assert isinstance(pending.value.__cause__, SandboxApiException)
    assert not server.fail_status_once and server.sandboxes[old]["state"] == "Stopping"
    assert len(server.create_bodies) == 1 and len(provider._retiring) == 1
    server.requests.clear()
    a = provider.acquire("thread-1", user_id="user-1")
    assert ("DELETE", f"/v1/sandboxes/{old}") not in server.requests
    assert set(server.sandboxes) == {provider._sandboxes[a].remote_id}
    assert not provider._retiring and not provider._pending_deletions


@pytest.mark.parametrize("status", ["Running", "503", "Unknown"])
def test_workspace_handoff_blocks_unlisted_holder_until_confirmed(opensandbox_server, status: str) -> None:
    server = opensandbox_server.server
    provider = opensandbox_server.make({"thread_workspace": {"size": "2Gi"}, "replicas": 2, "sandbox_timeout": 0})
    old = _evict_with_delete_timeout(provider, server)
    server.unlisted.add(old)
    path = f"/v1/sandboxes/{old}"
    server.requests.clear()
    if status != "Running":
        if status == "503":
            server.fail_status_once.add(old)
        else:
            server.sandboxes[old]["state"] = status
        with pytest.raises(SandboxCapacityExceededError):
            provider.acquire("thread-1", user_id="user-1")
        assert server.requests == [("GET", "/v1/sandboxes"), ("GET", path)]
        assert len(server.create_bodies) == 1 and provider._replica_count() == (2, 1)
        assert not provider._reserved_creates and not server.fail_status_once
        server.sandboxes[old]["state"] = "Running"
        server.requests.clear()

    server.stopping_polls = 2
    a = provider.acquire("thread-1", user_id="user-1")
    assert set(server.sandboxes) == {provider._sandboxes[a].remote_id}
    assert server.requests[:7] == [("GET", "/v1/sandboxes"), ("GET", path), ("DELETE", path), ("GET", path), ("GET", path), ("GET", path), ("POST", "/v1/sandboxes")]
    assert not provider._retiring and not provider._pending_deletions


def test_thread_workspace_handoff_keeps_unconfirmed_generation_for_retry(opensandbox_server) -> None:
    server = opensandbox_server.server
    provider = opensandbox_server.make({"thread_workspace": {"size": "2Gi"}, "replicas": 3, "sandbox_timeout": 0})
    unconfirmed = _evict_with_delete_timeout(provider, server)
    # A live ID with a different claim must not be killed by this handoff.
    server.sandboxes[unconfirmed]["metadata"]["deer_flow_workspace"] = _claim("other-user", "thread-1")
    confirmed = _evict_with_delete_timeout(provider, server)
    other = _evict_with_delete_timeout(provider, server, "other")
    del server.sandboxes[other]
    assert provider._replica_count() == (3, 3)

    server.requests.clear()
    sandbox_id = provider.acquire("thread-1", user_id="user-1")
    assert ("GET", f"/v1/sandboxes/{unconfirmed}") in server.requests
    assert ("DELETE", f"/v1/sandboxes/{unconfirmed}") not in server.requests
    assert ("GET", f"/v1/sandboxes/{other}") not in server.requests
    assert confirmed not in server.sandboxes
    assert list(provider._pending_deletions[sandbox_id].values()) == [unconfirmed]
    assert provider._replica_count() == (3, 3)

    server.requests.clear()
    provider.shutdown()
    assert ("DELETE", f"/v1/sandboxes/{other}") in server.requests
    assert ("DELETE", f"/v1/sandboxes/{unconfirmed}") in server.requests
    assert ("DELETE", f"/v1/sandboxes/{confirmed}") not in server.requests


def test_thread_workspace_does_not_create_beside_a_claim_that_stays_held(opensandbox_server) -> None:
    server = opensandbox_server.server
    server.add_running({"deer_flow_workspace": _claim("user-1", "thread-1")})
    server.stopping_polls = None
    provider = opensandbox_server.make({"thread_workspace": {"size": "2Gi"}, "ready_timeout": 0.05})

    with pytest.raises(RuntimeError, match="still hold workspace claim"):
        provider.acquire("thread-1", user_id="user-1")

    assert server.create_bodies == []


def test_deleted_upload_stays_deleted_after_the_sandbox_is_recreated(opensandbox_server) -> None:
    server = opensandbox_server.server
    gateway_uploads = opensandbox_server.paths.sandbox_uploads_dir("thread-1", user_id="user-1")
    gateway_uploads.mkdir(parents=True)
    claim = server.claim_dir(_claim("user-1", "thread-1"))
    (claim / "uploads").mkdir(parents=True)
    (claim / "workspace").mkdir()
    for name in ("live.txt", "later.txt", "kept file.txt", "-dash.txt"):
        (gateway_uploads / name).write_text(name)
        (claim / "uploads" / name).write_text(name)
    (claim / "workspace" / "notes.md").write_text("agent work")
    provider = opensandbox_server.make({"thread_workspace": {"size": "2Gi"}})
    provider.acquire("thread-1", user_id="user-1")

    # Deleted while a sandbox is live: its copy goes at once.
    (gateway_uploads / "live.txt").unlink()
    provider.delete_thread_upload("thread-1", "live.txt", user_id="user-1")
    assert not (claim / "uploads" / "live.txt").exists()

    # Deleted while no sandbox runs: the next sandbox drops the claim's copy.
    provider.shutdown()
    (gateway_uploads / "later.txt").unlink()
    restarted = opensandbox_server.make({"thread_workspace": {"size": "2Gi"}})
    restarted.delete_thread_upload("thread-1", "later.txt", user_id="user-1")
    restarted.acquire("thread-1", user_id="user-1")

    assert sorted(entry.name for entry in (claim / "uploads").iterdir()) == ["-dash.txt", "kept file.txt"]
    assert (claim / "workspace" / "notes.md").read_text() == "agent work"
    # Applied deletions are not replayed on later sandboxes.
    assert list(restarted._upload_deletions_dir("thread-1", "user-1").iterdir()) == []


def test_fresh_gateway_uploads_dir_keeps_retained_uploads(opensandbox_server) -> None:
    # The Gateway's thread data was lost or restored while the claim survived.
    claim = opensandbox_server.server.claim_dir(_claim("user-1", "thread-1"))
    (claim / "uploads").mkdir(parents=True)
    (claim / "uploads" / "report.pdf").write_text("pdf")
    opensandbox_server.paths.sandbox_uploads_dir("thread-1", user_id="user-1").mkdir(parents=True)
    provider = opensandbox_server.make({"thread_workspace": {"size": "2Gi"}})

    provider.acquire("thread-1", user_id="user-1")

    assert (claim / "uploads" / "report.pdf").read_text() == "pdf"


def test_upload_deleted_then_uploaded_again_stays(opensandbox_server) -> None:
    gateway_uploads = opensandbox_server.paths.sandbox_uploads_dir("thread-1", user_id="user-1")
    gateway_uploads.mkdir(parents=True)
    claim = opensandbox_server.server.claim_dir(_claim("user-1", "thread-1"))
    (claim / "uploads").mkdir(parents=True)
    (claim / "uploads" / "data.csv").write_text("new")
    provider = opensandbox_server.make({"thread_workspace": {"size": "2Gi"}})
    provider.delete_thread_upload("thread-1", "data.csv", user_id="user-1")
    (gateway_uploads / "data.csv").write_text("new")

    provider.acquire("thread-1", user_id="user-1")

    assert (claim / "uploads" / "data.csv").read_text() == "new"
    assert list(provider._upload_deletions_dir("thread-1", "user-1").iterdir()) == []


def test_upload_deletion_waits_for_an_in_flight_acquire(opensandbox_server, monkeypatch: pytest.MonkeyPatch) -> None:
    gateway_uploads = opensandbox_server.paths.sandbox_uploads_dir("thread-1", user_id="user-1")
    gateway_uploads.mkdir(parents=True)
    (gateway_uploads / "old.txt").write_text("old")
    claim = opensandbox_server.server.claim_dir(_claim("user-1", "thread-1"))
    (claim / "uploads").mkdir(parents=True)
    (claim / "uploads" / "old.txt").write_text("old")
    provider = opensandbox_server.make({"thread_workspace": {"size": "2Gi"}})
    preparing, resume = threading.Event(), threading.Event()

    def slow_skill_view(*args, **kwargs) -> None:
        preparing.set()
        assert resume.wait(5)

    monkeypatch.setattr(OpenSandboxProvider, "_prepare_new_skill_view", slow_skill_view)
    acquiring = threading.Thread(target=provider.acquire, args=("thread-1",), kwargs={"user_id": "user-1"})
    acquiring.start()
    assert preparing.wait(5)
    # The new remote has reconciled the claim but is not published yet.
    (gateway_uploads / "old.txt").unlink()
    deleting = threading.Thread(target=provider.delete_thread_upload, args=("thread-1", "old.txt"), kwargs={"user_id": "user-1"})
    deleting.start()
    deleting.join(0.2)
    assert deleting.is_alive()

    resume.set()
    acquiring.join(5)
    deleting.join(5)

    assert not deleting.is_alive()
    assert not (claim / "uploads" / "old.txt").exists()


def test_failed_live_upload_deletion_retires_the_remote(opensandbox_server, monkeypatch: pytest.MonkeyPatch) -> None:
    server = opensandbox_server.server
    gateway_uploads = opensandbox_server.paths.sandbox_uploads_dir("thread-1", user_id="user-1")
    gateway_uploads.mkdir(parents=True)
    claim = server.claim_dir(_claim("user-1", "thread-1"))
    (claim / "uploads").mkdir(parents=True)
    (claim / "uploads" / "secret.txt").write_text("x")
    provider = opensandbox_server.make({"thread_workspace": {"size": "2Gi"}})
    sandbox_id = provider.acquire("thread-1", user_id="user-1")
    provider.release(sandbox_id)
    real_run_strict = OpenSandboxProvider._run_strict

    def failing_rm(sandbox, command: str, *, failure: str) -> None:
        if command.startswith("rm "):
            raise RuntimeError(failure)
        real_run_strict(sandbox, command, failure=failure)

    monkeypatch.setattr(OpenSandboxProvider, "_run_strict", staticmethod(failing_rm))

    provider.delete_thread_upload("thread-1", "secret.txt", user_id="user-1")

    # The warm remote that still holds the copy is never reused.
    assert provider._warm_pool == {} and provider._sandboxes == {} and server.sandboxes == {}
    assert provider._retiring == {}
    provider.acquire("thread-1", user_id="user-1")
    assert len(server.create_bodies) == 2
    assert not (claim / "uploads" / "secret.txt").exists()


@pytest.mark.parametrize("destroy_fails", [False, True])
def test_thread_deletion_keeps_the_slot_counted_until_the_remote_is_gone(opensandbox_server, monkeypatch: pytest.MonkeyPatch, destroy_fails: bool) -> None:
    provider = opensandbox_server.make({"thread_workspace": {"size": "2Gi"}, "replicas": 1, "overflow_policy": "reject", "sandbox_timeout": 3600})
    provider.acquire("thread-1", user_id="user-1")
    real_run_strict = OpenSandboxProvider._run_strict
    blocked: list[Exception] = []

    def cleanup_while_another_thread_acquires(sandbox, command: str, *, failure: str) -> None:
        with pytest.raises(SandboxCapacityExceededError) as caught:
            provider.acquire("thread-2", user_id="user-1")
        blocked.append(caught.value)
        real_run_strict(sandbox, command, failure=failure)

    monkeypatch.setattr(OpenSandboxProvider, "_run_strict", staticmethod(cleanup_while_another_thread_acquires))
    if destroy_fails:
        monkeypatch.setattr(OpenSandboxSandbox, "destroy", lambda self: (_ for _ in ()).throw(RuntimeError("server unavailable")))

        with pytest.raises(RuntimeError, match="server unavailable"):
            provider.delete_thread_storage("thread-1", user_id="user-1")
    else:
        provider.delete_thread_storage("thread-1", user_id="user-1")

    assert len(blocked) == 1
    assert provider._sandboxes == {} and provider._warm_pool == {} and provider._reserved_creates == set()
    # A remote whose deletion is unconfirmed keeps its slot until its lifetime ends.
    assert len(provider._retiring) == (1 if destroy_fails else 0)


@pytest.mark.parametrize("existing", ["cold", "warm", "active"])
def test_abandoned_thread_deletion_preserves_workspace_and_releases_capacity(opensandbox_server, existing) -> None:
    provider = opensandbox_server.make({"thread_workspace": {"size": "2Gi"}, "replicas": 2, "overflow_policy": "reject"})
    claim = opensandbox_server.server.claim_dir(_claim("user-1", "thread-1"))
    claim.mkdir(parents=True)
    marker = claim / "report.txt"
    marker.write_text("report", encoding="utf-8")
    if existing != "cold":
        sandbox_id = provider.acquire("thread-1", user_id="user-1")
        if existing == "warm":
            provider.release(sandbox_id)

    with provider.prepare_thread_storage_deletion("thread-1", user_id="user-1"):
        provider.acquire("thread-2", user_id="user-1")
        with pytest.raises(SandboxCapacityExceededError):
            provider.acquire("thread-3", user_id="user-1")

    assert marker.read_text(encoding="utf-8") == "report"
    provider.acquire("thread-3", user_id="user-1")
    assert len(opensandbox_server.server.sandboxes) == 2


def test_reused_workspace_keeps_uploads_without_a_gateway_uploads_dir(opensandbox_server) -> None:
    claim = opensandbox_server.server.claim_dir(_claim("user-1", "thread-1"))
    (claim / "uploads").mkdir(parents=True)
    (claim / "uploads" / "report.pdf").write_text("pdf")
    provider = opensandbox_server.make({"thread_workspace": {"size": "2Gi"}})

    provider.acquire("thread-1", user_id="user-1")

    assert (claim / "uploads" / "report.pdf").exists()


def test_thread_deletion_empties_the_claim_and_destroys_its_sandbox(opensandbox_server) -> None:
    server = opensandbox_server.server
    claim = server.claim_dir(_claim("user-1", "thread-1"))
    (claim / "workspace" / "deep").mkdir(parents=True)
    (claim / "workspace" / "deep" / "data.csv").write_text("rows")
    (claim / ".hidden").write_text("x")
    provider = opensandbox_server.make({"thread_workspace": {"size": "2Gi"}})

    provider.delete_thread_storage("thread-1", user_id="user-1")

    # The existing claim is emptied and kept for the operator's retention job.
    assert list(claim.iterdir()) == []
    assert server.create_bodies[0]["volumes"][0]["pvc"]["deleteOnSandboxTermination"] is True
    assert server.sandboxes == {}
    assert provider._sandboxes == {} and provider._thread_sandboxes == {} and provider._warm_pool == {}
    assert provider._reserved_creates == set()


def test_thread_deletion_leaves_no_claim_for_a_thread_that_never_had_one(opensandbox_server) -> None:
    server = opensandbox_server.server
    provider = opensandbox_server.make({"thread_workspace": {"size": "2Gi"}})

    provider.delete_thread_storage("thread-1", user_id="user-1")

    assert not server.claim_dir(_claim("user-1", "thread-1")).exists()
    assert server.sandboxes == {}


@pytest.mark.parametrize("released", [False, True])
def test_thread_deletion_uses_the_live_sandbox(opensandbox_server, released: bool) -> None:
    server = opensandbox_server.server
    provider = opensandbox_server.make({"thread_workspace": {"size": "2Gi"}})
    sandbox_id = provider.acquire("thread-1", user_id="user-1")
    claim = server.claim_dir(_claim("user-1", "thread-1"))
    (claim / "workspace" / "out.txt").write_text("result")
    if released:
        provider.release(sandbox_id)

    provider.delete_thread_storage("thread-1", user_id="user-1")

    assert len(server.create_bodies) == 1
    assert list(claim.iterdir()) == []
    assert server.sandboxes == {}
    assert provider._sandboxes == {} and provider._thread_sandboxes == {} and provider._warm_pool == {}


def test_thread_deletion_without_workspace_starts_no_sandbox(opensandbox_server) -> None:
    provider = opensandbox_server.make()

    provider.delete_thread_storage("thread-1", user_id="user-1")

    assert opensandbox_server.server.requests == []


@pytest.mark.parametrize("released", [False, True])
def test_thread_deletion_without_workspace_destroys_live_sandbox(monkeypatch: pytest.MonkeyPatch, released: bool) -> None:
    provider, sdk = _install(monkeypatch)
    try:
        sandbox_id = provider.acquire("thread-1", user_id="user-1")
        if released:
            provider.release(sandbox_id)

        provider.delete_thread_storage("thread-1", user_id="user-1")

        assert len(sdk.create_calls) == 1
        assert sdk.remotes[0].destroy_calls == 1
        assert provider._sandboxes == {} and provider._warm_pool == {} and provider._thread_sandboxes == {}
        assert provider._reserved_creates == set() and provider._retiring == {}
    finally:
        provider.shutdown()


def test_abandoned_thread_deletion_without_workspace_preserves_live_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sdk = _install(monkeypatch)
    try:
        sandbox_id = provider.acquire("thread-1", user_id="user-1")

        with provider.prepare_thread_storage_deletion("thread-1", user_id="user-1"):
            pass

        assert sdk.remotes[0].destroy_calls == 0
        assert sandbox_id in provider._sandboxes
    finally:
        provider.shutdown()


@pytest.mark.parametrize("released", [False, True])
@pytest.mark.parametrize("not_found", [False, True])
def test_thread_deletion_without_workspace_retries_failed_remote_termination(monkeypatch: pytest.MonkeyPatch, released: bool, not_found: bool) -> None:
    provider, sdk = _install(monkeypatch, config={"replicas": 1, "overflow_policy": "reject", "sandbox_timeout": 0})
    destroy_error = RuntimeError("server unavailable")
    manager_error = _TerminalApiError("gone", 404) if not_found else RuntimeError("manager unavailable")

    class _FakeManager:
        instances: list[_FakeManager] = []
        fail_kill = True

        @classmethod
        def create(cls, config: _FakeConnectionConfig) -> _FakeManager:
            manager = cls()
            cls.instances.append(manager)
            return manager

        def __init__(self) -> None:
            self.kill_calls: list[str] = []
            self.closed = False

        def kill_sandbox(self, remote_id: str) -> None:
            self.kill_calls.append(remote_id)
            if self.fail_kill:
                raise manager_error

        def get_sandbox_info(self, remote_id: str):
            if self.fail_kill:
                return types.SimpleNamespace(status=types.SimpleNamespace(state="Running"))
            raise _TerminalApiError("gone", 404)

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr("deerflow.community.opensandbox.provider._import_manager", lambda: (_FakeManager, object))
    try:
        sandbox_id = provider.acquire("thread-1", user_id="user-1")
        sandbox = provider._sandboxes[sandbox_id]
        remote = sdk.remotes[0]
        remote.destroy_error = destroy_error
        if released:
            provider.release(sandbox_id)

        with pytest.raises(RuntimeError, match="server unavailable") as caught:
            provider.delete_thread_storage("thread-1", user_id="user-1")

        assert caught.value is destroy_error
        assert sandbox.is_closed is True
        assert remote.destroy_calls == 1
        assert provider._sandboxes == {} and provider._warm_pool == {} and provider._thread_sandboxes == {}
        assert len(provider._retiring) == 1 and len(provider._pending_deletions[sandbox_id]) == 1
        with pytest.raises(SandboxCapacityExceededError):
            provider.acquire("thread-2", user_id="user-1")
        probe = _FakeManager.instances.pop()
        assert probe.closed and not probe.kill_calls

        if not_found:
            provider.delete_thread_storage("thread-1", user_id="user-1")
            assert provider._retiring == {} and provider._pending_deletions == {}
            assert len(_FakeManager.instances) == 1
            assert _FakeManager.instances[0].kill_calls == [remote.id]
            assert _FakeManager.instances[0].closed is True
            assert provider.acquire("thread-2", user_id="user-1") in provider._sandboxes
            return

        with pytest.raises(RuntimeError, match="manager unavailable"):
            provider.delete_thread_storage("thread-1", user_id="user-1")

        assert len(_FakeManager.instances) == 1
        assert _FakeManager.instances[0].kill_calls == [remote.id]
        assert _FakeManager.instances[0].closed is True
        assert len(provider._retiring) == 1 and len(provider._pending_deletions[sandbox_id]) == 1
        with pytest.raises(SandboxCapacityExceededError):
            provider.acquire("thread-2", user_id="user-1")

        probe = _FakeManager.instances.pop()
        assert probe.closed and not probe.kill_calls
        _FakeManager.fail_kill = False
        provider.delete_thread_storage("thread-1", user_id="user-1")

        assert len(_FakeManager.instances) == 2
        assert _FakeManager.instances[1].kill_calls == [remote.id]
        assert _FakeManager.instances[1].closed is True
        assert provider._retiring == {} and provider._pending_deletions == {}
        assert provider.acquire("thread-2", user_id="user-1") in provider._sandboxes
    finally:
        provider.shutdown()


def test_expired_retiring_remote_drops_its_pending_deletion(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sdk = _install(monkeypatch, config={"replicas": 1, "overflow_policy": "reject", "sandbox_timeout": 1})
    try:
        sandbox_id = provider.acquire("thread-1", user_id="user-1")
        sdk.remotes[0].destroy_error = RuntimeError("server unavailable")
        with pytest.raises(RuntimeError, match="server unavailable"):
            provider.delete_thread_storage("thread-1", user_id="user-1")

        retiring_key = next(iter(provider._retiring))
        provider._retiring[retiring_key] = time.monotonic() - 1
        provider.acquire("thread-2", user_id="user-1")

        assert provider._pending_deletions == {}
        assert provider._retiring == {}
        assert sandbox_id not in provider._sandboxes
    finally:
        provider.shutdown()


@pytest.mark.parametrize("filename", ["", ".", "..", "a/b"])
def test_delete_thread_upload_rejects_paths(monkeypatch: pytest.MonkeyPatch, filename: str) -> None:
    provider, _ = _install(monkeypatch)

    with pytest.raises(ValueError, match="Invalid upload filename"):
        provider.delete_thread_upload("thread-1", filename, user_id="user-1")
    provider.shutdown()


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("2Gi", "must be a mapping"),
        ({}, "size must be a positive quantity"),
        ({"size": " "}, "size must be a positive quantity"),
        ({"size": 0}, "size must be a positive quantity"),
        ({"size": "0"}, "size must be a positive quantity"),
        ({"size": "0Gi"}, "size must be a positive quantity"),
        ({"size": "-1Gi"}, "size must be a positive quantity"),
        ({"size": "2 Gi"}, "size must be a positive quantity"),
        ({"size": "lots"}, "size must be a positive quantity"),
        ({"size": "2Gi", "storage_class": 1}, "storage_class must be a string"),
        ({"size": "2Gi", "claim_prefix": "WS-"}, "claim_prefix must start with a lowercase letter"),
        ({"size": "2Gi", "claim_prefix": "-ws"}, "claim_prefix must start with a lowercase letter"),
        ({"size": "2Gi", "claim_prefix": "w" * 42}, "claim_prefix must start with a lowercase letter"),
        ({"size": "2Gi", "mount_path": "/data"}, "unknown keys: mount_path"),
    ],
)
def test_provider_rejects_invalid_thread_workspace(monkeypatch: pytest.MonkeyPatch, value: Any, message: str) -> None:
    with pytest.raises(ValueError, match=f"sandbox.thread_workspace.*{message}"):
        _install(monkeypatch, config={"thread_workspace": value})


@pytest.mark.parametrize("value", ["true", "false", 1, 0])
def test_provider_rejects_non_boolean_secure_access(monkeypatch: pytest.MonkeyPatch, value: Any) -> None:
    with pytest.raises(ValueError, match="sandbox.secure_access must be true or false"):
        _install(monkeypatch, config={"secure_access": value})


@pytest.mark.parametrize(
    ("configured", "expected"),
    [({}, False), ({"use_server_proxy": None}, False), ({"use_server_proxy": False}, False), ({"use_server_proxy": True}, True)],
)
def test_create_forwards_use_server_proxy(monkeypatch: pytest.MonkeyPatch, configured: dict[str, Any], expected: bool) -> None:
    provider, sdk = _install(monkeypatch, config=configured)

    try:
        provider.acquire("thread-1", user_id="user-1")
        assert sdk.create_calls[0]["connection_config"].kwargs["use_server_proxy"] is expected
    finally:
        provider.shutdown()


@pytest.mark.parametrize("value", ["true", "false", 1, 0])
def test_provider_rejects_non_boolean_use_server_proxy(monkeypatch: pytest.MonkeyPatch, value: Any) -> None:
    with pytest.raises(ValueError, match=r"sandbox\.use_server_proxy must be true or false"):
        _install(monkeypatch, config={"use_server_proxy": value})


@pytest.mark.parametrize(
    ("config_key", "value", "message"),
    [
        ("request_timeout", float("nan"), "sandbox.request_timeout must be positive"),
        ("request_timeout", float("inf"), "sandbox.request_timeout must be positive"),
        ("ready_timeout", float("nan"), "sandbox.ready_timeout must be positive"),
        ("ready_timeout", float("inf"), "sandbox.ready_timeout must be positive"),
        ("sandbox_timeout", float("nan"), "sandbox.sandbox_timeout must be non-negative"),
        ("sandbox_timeout", float("inf"), "sandbox.sandbox_timeout must be non-negative"),
    ],
)
def test_provider_rejects_non_finite_timeouts(
    monkeypatch: pytest.MonkeyPatch,
    config_key: str,
    value: float,
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        _install(monkeypatch, config={config_key: value})


@pytest.mark.parametrize("exit_code", [17, None])
def test_bootstrap_failure_destroys_created_remote(monkeypatch: pytest.MonkeyPatch, exit_code: int | None) -> None:
    sdk = _FakeSandboxClass(lambda index: _FakeRemote(f"remote-{index}", bootstrap_exit_code=exit_code))
    provider, _ = _install(monkeypatch, sdk=sdk)
    with pytest.raises(RuntimeError, match="bootstrap"):
        provider.acquire("thread-1", user_id="user-1")
    assert sdk.remotes[0].destroy_calls == 1
    assert provider._sandboxes == {}
    assert provider._warm_pool == {}
    provider.shutdown()


def test_scope_reuse_and_user_thread_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sdk = _install(monkeypatch)
    first = provider.acquire("thread-1", user_id="user-1")
    assert provider.acquire("thread-1", user_id="user-1") == first
    other_user = provider.acquire("thread-1", user_id="user-2")
    other_thread = provider.acquire("thread-2", user_id="user-1")
    assert len({first, other_user, other_thread}) == 3
    assert len(sdk.create_calls) == 3
    assert sdk.remotes[0].renew_calls == [timedelta(hours=4)]
    assert len({id(call["connection_config"]) for call in sdk.create_calls}) == 3
    provider.shutdown()


def test_active_scope_terminal_renewal_failure_rebuilds_in_same_acquire(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sdk = _install(monkeypatch)
    sandbox_id = provider.acquire("thread-1", user_id="user-1")
    sdk.remotes[0].renew_error = _TerminalApiError("sandbox expired", status_code=410)

    assert provider.acquire("thread-1", user_id="user-1") == sandbox_id
    assert len(sdk.create_calls) == 2
    assert sdk.remotes[0].destroy_calls == 1
    replacement = provider.get(sandbox_id)
    assert replacement is not None and replacement.remote_id == "remote-2"
    provider.shutdown()


def test_active_scope_non_terminal_renewal_failure_is_not_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sdk = _install(monkeypatch)
    sandbox_id = provider.acquire("thread-1", user_id="user-1")
    sdk.remotes[0].renew_error = RuntimeError("temporary management failure")

    with pytest.raises(RuntimeError, match="temporary management failure"):
        provider.acquire("thread-1", user_id="user-1")
    assert len(sdk.create_calls) == 1
    assert sdk.remotes[0].destroy_calls == 0
    assert provider.get(sandbox_id) is not None
    sdk.remotes[0].renew_error = None
    provider.shutdown()


def test_release_and_same_scope_warm_reclaim(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sdk = _install(monkeypatch)
    sandbox_id = provider.acquire("thread-1", user_id="user-1")
    provider.release(sandbox_id)
    assert sandbox_id not in provider._sandboxes
    assert sandbox_id in provider._warm_pool
    assert provider.acquire("thread-1", user_id="user-1") == sandbox_id
    assert len(sdk.create_calls) == 1
    assert sdk.remotes[0].commands.calls[-1][0] == "true"
    provider.shutdown()


def test_scoped_thread_metadata_is_a_valid_label(monkeypatch):
    provider, sdk = _install(monkeypatch)
    try:
        first = SkillSandboxScope("thread-1", {"skill-a"})
        second = SkillSandboxScope("thread-1", {"skill-b"})
        assert provider.acquire(first, user_id="user-1") != provider.acquire(second, user_id="user-1")
        labels = [call["metadata"]["deer_flow_thread"] for call in sdk.create_calls]
        assert len(set(labels)) == 2
        assert all(re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,61}[a-z0-9]", label) for label in labels)
    finally:
        provider.shutdown()


@pytest.mark.anyio
async def test_deferred_skill_view_rejects_unshared_workspace_before_acquiring(monkeypatch):
    from deerflow.sandbox import tools

    provider, sdk = _install(monkeypatch)
    set_sandbox_provider(provider)
    try:
        lead_runtime = Runtime(context={"thread_id": "thread-1", "user_id": "user-1"})
        lead_middleware = SandboxMiddleware(available_skills=None)
        await lead_middleware.abefore_agent({}, lead_runtime)
        lead_state: dict[str, Any] = {}
        lead_tool_runtime = types.SimpleNamespace(context=lead_runtime.context, state=lead_state, config={})
        async with tools.sandbox_authorization_scope_async(lead_tool_runtime):
            lead_sandbox = await tools.ensure_sandbox_initialized_async(lead_tool_runtime)
            lead_sandbox.write_file("/mnt/user-data/workspace/handoff.txt", "handoff payload")

        shared_child_runtime = Runtime(context={"thread_id": "thread-1", "user_id": "user-1", "is_subagent": True})
        shared_child_mw = SandboxMiddleware(owns_agent_skill_projection=False)
        await shared_child_mw.abefore_agent(dict(lead_state), shared_child_runtime)
        shared_child_tool_runtime = types.SimpleNamespace(context=shared_child_runtime.context, state=dict(lead_state), config={})
        async with tools.sandbox_authorization_scope_async(shared_child_tool_runtime):
            shared_child_sandbox = await tools.ensure_sandbox_initialized_async(shared_child_tool_runtime)
            assert shared_child_sandbox.read_file("/mnt/user-data/workspace/handoff.txt") == "handoff payload"
        assert len(sdk.create_calls) == 1

        runtime = Runtime(context={"thread_id": "thread-1", "user_id": "user-1", "is_subagent": True})
        middleware = SandboxMiddleware(available_skills={"specialist"}, owns_agent_skill_projection=False, isolate_skill_files=True)
        state_update = await middleware.abefore_agent(dict(lead_state), runtime)
        tool_state = {**lead_state, **(state_update or {})}
        tool_runtime = types.SimpleNamespace(context=runtime.context, state=tool_state, config={})
        async with tools.sandbox_authorization_scope_async(tool_runtime):
            with pytest.raises(SandboxRuntimeError, match="cannot share the thread workspace") as error:
                await tools.ensure_sandbox_initialized_async(tool_runtime)
        assert "using the default shared skill catalog, configure an explicit matching skills list" in str(error.value)
        assert "For request-scoped skill storage or separate skill views, use a provider with shared thread storage." in str(error.value)
        assert "sandbox_id" not in runtime.context
        assert len(sdk.create_calls) == 1
    finally:
        reset_sandbox_provider()
        provider.shutdown()


@pytest.fixture
def opensandbox_skill_view(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    shell = shutil.which("sh")
    if os.name != "posix" or shell is None:
        pytest.skip("requires a POSIX remote filesystem and shell")
    paths = Paths(base_dir=tmp_path / "host")
    canonical = tmp_path / "skills"
    remote_roots = tmp_path / "remote"
    remote_roots.mkdir()
    skills_root = "/mnt/team skills"
    config = _stub_config()
    config.skills = SkillsConfig(path=str(canonical), container_path=skills_root)
    extensions = ExtensionsConfig(skills={"disabled": SkillStateConfig(enabled=False)})
    monkeypatch.setattr("deerflow.config.get_app_config", lambda: config)
    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: paths)
    monkeypatch.setattr("deerflow.config.extensions_config.ExtensionsConfig.from_file", lambda *a, **kw: extensions)
    monkeypatch.setattr("deerflow.config.extensions_config.get_extensions_config", lambda: extensions)

    def create_remote(index):
        remote = _FakeRemote(f"remote-{index}")
        remote.skill_root = (remote_roots / remote.id).resolve()
        run_fallback = remote.commands.run

        def run(command, *, opts=None):
            if skills_root not in command:
                return run_fallback(command, opts=opts)
            command = command.replace(shlex.quote(skills_root), shlex.quote(str(remote.skill_root)))
            command = command.replace(skills_root + "/", str(remote.skill_root) + "/")
            proc = subprocess.run([shell, "-c", command], capture_output=True, text=True, encoding="utf-8", check=False, timeout=5)
            return _execution(stdout=tuple(proc.stdout.splitlines()), stderr=(proc.stderr,), exit_code=proc.returncode)

        def write(path, data, *, mode):
            remote.files.calls.append(("write_file", path))
            target = remote.skill_root / path.removeprefix(skills_root + "/")
            target.write_bytes(data)
            target.chmod(int(str(mode), 8))

        remote.commands.run = run
        remote.files.write_file = write
        return remote

    sdk = _FakeSandboxClass(create_remote)
    monkeypatch.setattr("deerflow.community.opensandbox.provider.get_app_config", lambda: config)
    monkeypatch.setattr("deerflow.sandbox.middleware.authorize_sandbox_execution", lambda **_: None)
    monkeypatch.setattr("deerflow.community.opensandbox.provider._import_sdk", lambda: (sdk, _FakeConnectionConfig, _FakeRunCommandOpts))
    provider = OpenSandboxProvider()
    set_sandbox_provider(provider)

    def skill(name, *, owner=None):
        root = canonical / "public" if owner is None else paths.user_custom_skills_dir(owner)
        file = root / name / "SKILL.md"
        file.parent.mkdir(parents=True)
        file.write_text(f"---\nname: {name}\ndescription: Demo skill\n---\n\n{name}\n", encoding="utf-8")
        return file.parent

    try:
        yield types.SimpleNamespace(provider=provider, sdk=sdk, paths=paths, config=config, skill=skill)
    finally:
        reset_sandbox_provider()
        provider.shutdown()
        _make_tree_writable(remote_roots)


def _make_tree_writable(root: Path) -> None:
    if not root.exists():
        return
    for dirpath, _dirnames, filenames in os.walk(root):
        try:
            os.chmod(dirpath, os.stat(dirpath).st_mode | 0o200)
        except OSError:
            pass
        for fname in filenames:
            target = Path(dirpath) / fname
            if not target.is_symlink():
                try:
                    os.chmod(target, target.stat().st_mode | 0o200)
                except OSError:
                    pass


def _remote_skills(remote):
    return {item.parent.name for item in remote.skill_root.rglob("SKILL.md")}


def test_opensandbox_vouches_only_for_the_thread_view_its_remote_holds(opensandbox_skill_view):
    from deerflow.skills.projection import read_published_thread_skill_view

    env = opensandbox_skill_view
    env.skill("alpha")
    env.skill("beta")
    storage = get_or_new_user_skill_storage("alice", app_config=env.config)
    paths = get_thread_skill_projection_paths(storage, "thread")

    def prepare(allowlist):
        runtime = Runtime(context={"thread_id": "thread", "user_id": "alice"})
        SandboxMiddleware(lazy_init=True, available_skills=allowlist).before_agent({}, runtime)
        return read_published_thread_skill_view(paths, allowlist)[1].view_signature

    def preserves(signature):
        return env.provider.can_preserve_skill_view("thread", user_id="alice", view_signature=signature)

    alpha = prepare({"alpha"})
    # No remote yet: the next acquire installs the host view.
    assert preserves(alpha)
    sandbox_id = env.provider.acquire("thread", user_id="alice")
    remote = env.sdk.remotes[0]
    assert _remote_skills(remote) == {"alpha"}
    assert env.provider.get(sandbox_id).skill_view_signature == alpha
    assert preserves(alpha)
    assert not preserves("0" * 64)

    # Another run syncs a different view into the active remote.
    both = prepare({"alpha", "beta"})
    assert _remote_skills(remote) == {"alpha", "beta"}
    assert not preserves(alpha)
    assert preserves(both)

    # A parked remote is given the host view again when it is reclaimed.
    env.provider.release(sandbox_id)
    assert preserves(both)
    assert env.provider.acquire("thread", user_id="alice") == sandbox_id
    assert env.sdk.remotes == [remote]
    assert _remote_skills(remote) == {"alpha", "beta"}
    assert env.provider.get(sandbox_id).skill_view_signature == both


def test_opensandbox_vouches_for_a_sync_that_has_not_captured_yet(opensandbox_skill_view, monkeypatch):
    from deerflow.skills.projection import ensure_thread_skill_projection, read_published_thread_skill_view

    env = opensandbox_skill_view
    env.skill("alpha")
    env.skill("beta")
    storage = get_or_new_user_skill_storage("alice", app_config=env.config)
    paths = get_thread_skill_projection_paths(storage, "thread")

    def prepare(allowlist):
        runtime = Runtime(context={"thread_id": "thread", "user_id": "alice"})
        SandboxMiddleware(lazy_init=True, available_skills=allowlist).before_agent({}, runtime)
        return read_published_thread_skill_view(paths, allowlist)[1].view_signature

    def preserves(signature):
        return env.provider.can_preserve_skill_view("thread", user_id="alice", view_signature=signature)

    prepare({"alpha"})
    sandbox_id = env.provider.acquire("thread", user_id="alice")
    # The host view the next sync will install.
    ensure_thread_skill_projection(storage, "thread", {"alpha", "beta"})
    current = read_published_thread_skill_view(paths, {"alpha", "beta"})[1].view_signature
    upload = env.provider._upload_skill_projection
    seen = []

    def ask_then_upload(*args, **kwargs):
        # A lead turn re-syncs the active remote; a pin taken before this
        # upload captures under the projection lock gets that view anyway.
        seen.append((env.provider.get(sandbox_id).skill_view_signature, preserves(current)))
        return upload(*args, **kwargs)

    monkeypatch.setattr(env.provider, "_upload_skill_projection", ask_then_upload)
    assert prepare({"alpha", "beta"}) == current

    assert seen == [(None, True)]
    assert env.provider.get(sandbox_id).skill_view_signature == current
    assert env.provider._installing_skill_views == {}


def test_opensandbox_vouches_for_a_new_remote_by_its_capture_until_registered(opensandbox_skill_view, monkeypatch):
    from deerflow.skills.projection import ensure_thread_skill_projection, read_published_thread_skill_view

    env = opensandbox_skill_view
    env.skill("alpha")
    env.skill("beta")
    storage = get_or_new_user_skill_storage("alice", app_config=env.config)
    paths = get_thread_skill_projection_paths(storage, "thread")
    runtime = Runtime(context={"thread_id": "thread", "user_id": "alice"})
    SandboxMiddleware(lazy_init=True, available_skills={"alpha"}).before_agent({}, runtime)
    alpha = read_published_thread_skill_view(paths, {"alpha"})[1].view_signature

    def preserves(signature):
        return env.provider.can_preserve_skill_view("thread", user_id="alice", view_signature=signature)

    prepare_view = env.provider._prepare_new_skill_view
    seen = []

    def install_then_rebuild_the_host_view(sandbox, **kwargs):
        prepare_view(sandbox, **kwargs)
        # Installed, not yet registered; the host view changes meanwhile.
        ensure_thread_skill_projection(storage, "thread", {"alpha", "beta"})
        both = read_published_thread_skill_view(paths, {"alpha", "beta"})[1].view_signature
        seen.append((preserves(alpha), preserves(both)))

    monkeypatch.setattr(env.provider, "_prepare_new_skill_view", install_then_rebuild_the_host_view)
    sandbox_id = env.provider.acquire("thread", user_id="alice")

    assert seen == [(True, False)]
    assert _remote_skills(env.sdk.remotes[0]) == {"alpha"}
    assert env.provider.get(sandbox_id).skill_view_signature == alpha
    assert env.provider._installing_skill_views == {}


def test_opensandbox_remote_keeps_a_pinned_view_until_the_pin_is_released(opensandbox_skill_view):
    from deerflow.sandbox.exceptions import SandboxRuntimeError
    from deerflow.skills.projection import pin_thread_skill_view, read_published_thread_skill_view

    env = opensandbox_skill_view
    env.skill("alpha")
    beta = env.skill("beta")
    storage = get_or_new_user_skill_storage("alice", app_config=env.config)
    paths = get_thread_skill_projection_paths(storage, "thread")

    def lead_run(allowlist):
        runtime = Runtime(context={"thread_id": "thread", "user_id": "alice"})
        SandboxMiddleware(lazy_init=True, available_skills=allowlist).before_agent({}, runtime)
        return read_published_thread_skill_view(paths, allowlist)[1]

    revision = lead_run({"alpha"})
    pin = pin_thread_skill_view(
        storage,
        "thread",
        revision,
        skills=("alpha",),
        owner="item-1:worker",
        holder="batch b-1",
        ttl_seconds=60,
        preserves=lambda signature: env.provider.can_preserve_skill_view("thread", user_id="alice", view_signature=signature),
    )
    assert pin is not None

    # The batch item's acquire installs the pinned view on a new remote.
    sandbox_id = env.provider.acquire("thread", user_id="alice")
    remote = env.sdk.remotes[0]
    assert _remote_skills(remote) == {"alpha"}
    assert env.provider.get(sandbox_id).skill_view_signature == revision.view_signature

    # A lead run of another skill view fails and leaves the remote alone; one
    # of the same view keeps working after an unrelated skill changed.
    with pytest.raises(SandboxRuntimeError, match="batch b-1"):
        lead_run({"alpha", "beta"})
    (beta / "SKILL.md").write_text("---\nname: beta\ndescription: Edited\n---\n\nbeta v2\n", encoding="utf-8")
    assert lead_run({"alpha"}) == revision
    assert _remote_skills(remote) == {"alpha"}
    assert env.provider.get(sandbox_id).skill_view_signature == revision.view_signature
    assert pin.refresh() is True

    pin.release()
    both = lead_run({"alpha", "beta"})
    assert _remote_skills(remote) == {"alpha", "beta"}
    assert env.provider.get(sandbox_id).skill_view_signature == both.view_signature


def test_opensandbox_vouches_for_an_install_in_flight_by_what_it_captured(opensandbox_skill_view, monkeypatch):
    from deerflow.skills.projection import read_published_thread_skill_view

    env = opensandbox_skill_view
    env.skill("alpha")
    env.skill("beta")
    storage = get_or_new_user_skill_storage("alice", app_config=env.config)
    paths = get_thread_skill_projection_paths(storage, "thread")

    def prepare(allowlist):
        runtime = Runtime(context={"thread_id": "thread", "user_id": "alice"})
        SandboxMiddleware(lazy_init=True, available_skills=allowlist).before_agent({}, runtime)
        return read_published_thread_skill_view(paths, allowlist)[1].view_signature

    def preserves(signature):
        return env.provider.can_preserve_skill_view("thread", user_id="alice", view_signature=signature)

    alpha = prepare({"alpha"})
    sandbox_id = env.provider.acquire("thread", user_id="alice")
    sandbox = env.provider.get(sandbox_id)
    upload = env.provider._upload_skill_projection
    seen = []
    failing = False

    def upload_and_ask(*args, **kwargs):
        captured = upload(*args, **kwargs)
        # Captured, not yet moved in place; the scope's serializer is held.
        assert env.provider._acquire_serializer.has_pending(sandbox_id)
        seen.append((preserves(captured), preserves(alpha)))
        if failing:
            raise OSError("upload interrupted")
        return captured

    monkeypatch.setattr(env.provider, "_upload_skill_projection", upload_and_ask)
    both = prepare({"alpha", "beta"})
    assert seen == [(True, False)]
    assert sandbox.skill_view_signature == both
    assert env.provider._installing_skill_views == {}

    # A failed install vouches for nothing, and leaves no capture behind.
    failing = True
    with pytest.raises(RuntimeError, match="synchronize"):
        prepare({"alpha"})
    assert seen[-1] == (True, True)
    assert sandbox.skill_view_signature is None
    assert env.provider._installing_skill_views == {}


def test_opensandbox_skill_views_replace_on_warm_reuse(opensandbox_skill_view):
    env = opensandbox_skill_view
    package = env.skill("alpha")
    helper = package / "helper's script"
    helper.write_bytes(b"#!/bin/sh\n")
    helper.chmod(0o755)
    env.skill("beta")
    env.skill("disabled")
    env.skill("alice-only", owner="alice")
    env.skill("bob-only", owner="bob")

    alice_id = env.provider.acquire("thread", user_id="alice")
    alice = env.sdk.remotes[0]
    assert _remote_skills(alice) == {"alpha", "beta", "alice-only"}
    assert (alice.skill_root / "public" / "alpha" / helper.name).read_bytes() == helper.read_bytes()
    assert os.access(alice.skill_root / "public" / "alpha" / helper.name, os.X_OK)
    bob_id = env.provider.acquire("thread", user_id="bob")
    bob = env.sdk.remotes[1]
    assert bob_id != alice_id
    assert _remote_skills(bob) == {"alpha", "beta", "bob-only"}
    bob_projection = get_thread_skill_projection_paths(get_or_new_user_skill_storage("bob", app_config=env.config), "thread")
    with pytest.raises(RuntimeError, match="scope"):
        env.provider.sync_agent_skills(alice_id, thread_id="thread", user_id="bob", projection=bob_projection)
    with pytest.raises(RuntimeError, match="scope"):
        env.provider.sync_agent_skills(alice_id, thread_id="thread", user_id="alice", projection=bob_projection)
    assert _remote_skills(alice) == {"alpha", "beta", "alice-only"}
    env.provider.release(alice_id)

    for allowlist, expected in [({"alpha"}, {"alpha"}), (set(), set()), (None, {"alpha", "beta", "alice-only"})]:
        runtime = Runtime(context={"thread_id": "thread", "user_id": "alice"})
        # A fresh run defers acquisition; the first sandbox tool's acquire
        # reclaims the warm remote with the run's scoped view. The prepared
        # view is checkpointed, not acquired.
        update = SandboxMiddleware(lazy_init=True, available_skills=allowlist).before_agent({}, runtime)
        assert (update is None) == (allowlist is None)
        if update is not None:
            assert update[SHARED_THREAD_SKILL_VIEW_STATE_KEY] == tuple(sorted(allowlist))
        assert "sandbox_id" not in runtime.context
        assert env.provider.acquire("thread", user_id="alice") == alice_id
        assert _remote_skills(alice) == expected
        assert {p.name for p in alice.skill_root.iterdir()} == {"public", "custom", "legacy", "integrations"}
        env.provider.release(alice_id)
    assert len(env.sdk.remotes) == 2
    assert _remote_skills(bob) == {"alpha", "beta", "bob-only"}


def test_opensandbox_skill_projection_locks_readonly_and_unlocks_before_replace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    paths = Paths(base_dir=tmp_path / "host")
    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: paths)
    provider, sdk = _install(monkeypatch)
    projection = get_thread_skill_projection_paths(get_or_new_user_skill_storage("alice", app_config=_stub_config()), "thread-ro")
    for category_dir in (projection.public, projection.custom, projection.legacy, projection.integrations):
        category_dir.mkdir(parents=True, exist_ok=True)
    (projection.public / "demo").mkdir()
    (projection.public / "demo" / "SKILL.md").write_text("---\nname: demo\n---\n", encoding="utf-8")
    try:
        sandbox_id = provider.acquire("thread-ro", user_id="alice")
        provider.sync_agent_skills(sandbox_id, thread_id="thread-ro", user_id="alice", projection=projection)
        commands = [cmd for cmd, _ in sdk.remotes[0].commands.calls]
        stage_cmds = [cmd for cmd in commands if "mkdir -m 700 --" in cmd]
        swap_cmds = [cmd for cmd in commands if "mv --" in cmd and "rmdir --" in cmd]
        assert stage_cmds and "chmod -R -- u+w" in stage_cmds[-1]
        assert swap_cmds
        assert "chmod -R -- u+w" in swap_cmds[-1]
        assert "chmod -R -- a-w" in swap_cmds[-1]
    finally:
        provider.shutdown()


def test_opensandbox_policy_run_without_sandbox_tool_creates_no_remote(opensandbox_skill_view):
    env = opensandbox_skill_view
    env.skill("alpha")
    runtime = Runtime(context={"thread_id": "fresh", "user_id": "alice"})

    assert SandboxMiddleware(lazy_init=True, available_skills=set()).before_agent({}, runtime)[SHARED_THREAD_SKILL_VIEW_STATE_KEY] == ()
    assert env.sdk.remotes == []
    assert "sandbox_id" not in runtime.context

    # A later sandbox tool gets a remote holding only the (empty) scoped view.
    sandbox_id = env.provider.acquire("fresh", user_id="alice")
    remote = env.sdk.remotes[0]
    assert env.provider.get(sandbox_id) is not None
    assert _remote_skills(remote) == set()
    assert {p.name for p in remote.skill_root.iterdir()} == {"public", "custom", "legacy", "integrations"}


def test_opensandbox_policy_run_syncs_a_remote_an_upload_holds(opensandbox_skill_view):
    env = opensandbox_skill_view
    env.skill("alpha")
    # An upload acquired the thread's remote before the run started.
    sandbox_id = env.provider.acquire("thread", user_id="alice")
    remote = env.sdk.remotes[0]
    assert _remote_skills(remote) == {"alpha"}
    env.skill("beta")
    runtime = Runtime(context={"thread_id": "thread", "user_id": "alice"})

    # The active remote would be reused without the run's view: stay eager.
    update = SandboxMiddleware(lazy_init=True, available_skills={"alpha", "beta"}).before_agent({}, runtime)
    assert update["sandbox"] == {"sandbox_id": sandbox_id}
    assert update[SHARED_THREAD_SKILL_VIEW_STATE_KEY] == ("alpha", "beta")
    assert env.sdk.remotes == [remote]
    assert _remote_skills(remote) == {"alpha", "beta"}
    assert env.provider.acquire("thread", user_id="alice") == sandbox_id
    assert _remote_skills(remote) == {"alpha", "beta"}


def test_opensandbox_policy_run_syncs_a_remote_an_upload_is_initializing(opensandbox_skill_view, monkeypatch):
    env = opensandbox_skill_view
    env.skill("alpha")
    initial_skill_written = threading.Event()
    allow_publish = threading.Event()
    create_remote = env.sdk.remote_factory

    def create_paused_remote(index):
        remote = create_remote(index)
        write_file = remote.files.write_file

        def write(path, data, *, mode):
            write_file(path, data, mode=mode)
            if not initial_skill_written.is_set():
                initial_skill_written.set()
                assert allow_publish.wait(10)

        remote.files.write_file = write
        return remote

    monkeypatch.setattr(env.sdk, "remote_factory", create_paused_remote)
    runtime = Runtime(context={"thread_id": "thread", "user_id": "alice"})
    middleware = SandboxMiddleware(lazy_init=True, available_skills={"alpha", "beta"})
    decision_made = threading.Event()
    can_defer = middleware._can_defer_sandbox_acquisition

    def record_decision(*args):
        result = can_defer(*args)
        decision_made.set()
        return result

    monkeypatch.setattr(middleware, "_can_defer_sandbox_acquisition", record_decision)
    with ThreadPoolExecutor(max_workers=2) as executor:
        upload = executor.submit(env.provider.acquire, "thread", user_id="alice")
        try:
            assert initial_skill_written.wait(10)
            remote = env.sdk.remotes[0]
            assert _remote_skills(remote) == {"alpha"}
            env.skill("beta")
            # Another user's run on the same thread ID can still stay lazy.
            other_user = Runtime(context={"thread_id": "thread", "user_id": "bob"})
            assert SandboxMiddleware(lazy_init=True, available_skills={"alpha"}).before_agent({}, other_user)[SHARED_THREAD_SKILL_VIEW_STATE_KEY] == ("alpha",)
            run = executor.submit(middleware.before_agent, {}, runtime)
            assert decision_made.wait(10)
        finally:
            allow_publish.set()

        sandbox_id = upload.result(timeout=10)
        update = run.result(timeout=10)

    assert env.provider.acquire("thread", user_id="alice") == sandbox_id
    assert env.sdk.remotes == [remote]
    assert _remote_skills(remote) == {"alpha", "beta"}
    assert update["sandbox"] == {"sandbox_id": sandbox_id}
    assert update[SHARED_THREAD_SKILL_VIEW_STATE_KEY] == ("alpha", "beta")


@pytest.mark.parametrize("restricted", [False, True])
def test_opensandbox_skill_partial_upload_preserves_warm_workspace(opensandbox_skill_view, monkeypatch, restricted):
    env = opensandbox_skill_view
    env.skill("alpha")
    env.skill("beta")
    allowed = env.skill("allowed", owner="alice")
    (allowed / "asset").write_bytes(b"asset")
    sandbox_id = env.provider.acquire("thread", user_id="alice")
    remote = env.sdk.remotes[0]
    draft = "/mnt/user-data/workspace/draft.txt"
    remote.file_data[draft] = b"unsaved work"
    env.provider.release(sandbox_id)
    calls = []
    write = remote.files.write_file

    def fail_second_write(path, data, *, mode):
        calls.append(path)
        if len(calls) == 2:
            raise OSError("upload interrupted")
        write(path, data, mode=mode)

    monkeypatch.setattr(remote.files, "write_file", fail_second_write)
    runtime = Runtime(context={"thread_id": "thread", "user_id": "alice"})
    middleware = SandboxMiddleware(lazy_init=False, available_skills={"allowed"} if restricted else None)
    with pytest.raises(RuntimeError, match="skill projection"):
        middleware.before_agent({}, runtime)
    assert len(calls) == 2
    assert "sandbox_id" not in runtime.context
    assert env.provider.get(sandbox_id) is None
    assert remote.destroy_calls == 0
    assert (remote.skill_root / "custom" / "allowed").exists() is not restricted

    update = middleware.before_agent({}, runtime)
    assert update["sandbox"] == {"sandbox_id": sandbox_id}
    if restricted:
        assert update[SHARED_THREAD_SKILL_VIEW_STATE_KEY] == ("allowed",)
    assert len(env.sdk.remotes) == 1
    assert env.provider.get(sandbox_id).read_file(draft) == "unsaved work"
    assert _remote_skills(remote) == ({"allowed"} if restricted else {"alpha", "beta", "allowed"})
    assert {p.name for p in remote.skill_root.iterdir()} == {"public", "custom", "legacy", "integrations"}


def test_opensandbox_skill_upload_preserves_package_links(opensandbox_skill_view, tmp_path):
    # The fake remote runs the production commands with the host's utilities.
    probe = subprocess.run(["ln", "-sT", "--", "target", tmp_path / "ln-probe"], capture_output=True, check=False, timeout=5)
    if probe.returncode != 0:
        pytest.skip("host ln does not support -sT for the fake OpenSandbox remote")

    env = opensandbox_skill_view
    package = env.skill("allowed", owner="alice")
    assets = package / "assets"
    assets.mkdir()
    (assets / "data's.txt").write_bytes(b"data")
    (package / "file link").symlink_to("assets/data's.txt")
    (package / "dir link").symlink_to("assets", target_is_directory=True)
    (assets / "nested link").symlink_to("../file link")
    (assets / "empty").mkdir()
    (package / "empty link").symlink_to("assets/empty", target_is_directory=True)

    runtime = Runtime(context={"thread_id": "thread", "user_id": "alice"})
    assert SandboxMiddleware(lazy_init=True, available_skills={"allowed"}).before_agent({}, runtime)[SHARED_THREAD_SKILL_VIEW_STATE_KEY] == ("allowed",)
    env.provider.acquire("thread", user_id="alice")
    uploaded = env.sdk.remotes[0].skill_root / "custom" / "allowed"
    assert (uploaded / "file link").is_symlink()
    assert (uploaded / "file link").read_bytes() == b"data"
    assert (uploaded / "dir link").is_symlink()
    assert (uploaded / "dir link" / "data's.txt").read_bytes() == b"data"
    assert (uploaded / "assets" / "nested link").is_symlink()
    assert (uploaded / "assets" / "nested link").read_bytes() == b"data"
    assert (uploaded / "empty link").is_symlink()
    assert (uploaded / "empty link").is_dir()


def test_opensandbox_skill_upload_skips_unsafe_links_and_nonportable_names(opensandbox_skill_view, caplog):
    env = opensandbox_skill_view
    package = env.skill("alpha")
    env.skill("beta")
    (package / "external").symlink_to("../beta/SKILL.md")
    (package / "absolute").symlink_to(package / "SKILL.md")
    (package / "invalid\\name").write_bytes(b"skip")
    (package / "invalid\\directory").mkdir()
    (package / "invalid\\directory" / "child").write_bytes(b"skip")
    (package / "portable.txt").write_bytes(b"keep")
    (package / "broken").symlink_to("missing")

    env.provider.acquire("thread", user_id="alice")
    remote = env.sdk.remotes[0]
    assert _remote_skills(remote) == {"alpha", "beta"}
    uploaded = remote.skill_root / "public" / "alpha"
    assert {p.name for p in uploaded.iterdir()} == {"SKILL.md", "portable.txt"}
    assert (uploaded / "portable.txt").read_bytes() == b"keep"
    assert "non-portable" in caplog.text


def test_opensandbox_skill_upload_skips_non_utf8_filename(opensandbox_skill_view, caplog):
    env = opensandbox_skill_view
    package = env.skill("alpha")
    try:
        (package / os.fsdecode(b"non-utf8-\xff")).write_bytes(b"skip")
    except OSError as exc:
        if exc.errno in {errno.EILSEQ, errno.EINVAL, errno.EPERM}:
            pytest.skip("host filesystem cannot create a non-UTF-8 filename")
        raise

    env.provider.acquire("thread", user_id="alice")
    uploaded = env.sdk.remotes[0].skill_root / "public" / "alpha"
    assert {p.name for p in uploaded.iterdir()} == {"SKILL.md"}
    assert "non-portable" in caplog.text


def test_opensandbox_skill_sync_refuses_symlinked_remote_root(opensandbox_skill_view, tmp_path):
    env = opensandbox_skill_view
    sandbox_id = env.provider.acquire("thread", user_id="alice")
    remote = env.sdk.remotes[0]
    env.provider.release(sandbox_id)
    _make_tree_writable(remote.skill_root)
    shutil.rmtree(remote.skill_root)
    destination = tmp_path / "unmanaged"
    destination.mkdir()
    marker = destination / "public"
    marker.write_bytes(b"keep")
    remote.skill_root.symlink_to(destination, target_is_directory=True)

    with pytest.raises(RuntimeError, match="skill projection"):
        env.provider.acquire("thread", user_id="alice")
    assert marker.read_bytes() == b"keep"
    assert remote.destroy_calls == 1
    assert env.provider.get(sandbox_id) is None


@pytest.mark.parametrize("use_server_proxy", [False, True])
def test_opensandbox_skill_file_binary_sdk_payload(use_server_proxy):
    pytest.importorskip("opensandbox")
    from opensandbox.config.connection_sync import ConnectionConfigSync
    from opensandbox.models.sandboxes import SandboxEndpoint
    from opensandbox.sync.adapters.filesystem_adapter import FilesystemAdapterSync

    path = "/mnt/team skills/public/example/executable"
    content = b"\x00\xff\r\n"
    requests = []

    def reply(request):
        requests.append(request)
        assert request.url.path.endswith("/files/upload")
        body = request.read()
        assert content in body
        metadata = json.dumps({"path": path, "owner": None, "group": None, "mode": 755}).encode()
        assert metadata in body
        return httpx.Response(200)

    remote = _FakeRemote("wire")
    remote.files = FilesystemAdapterSync(
        ConnectionConfigSync(transport=httpx.MockTransport(reply), use_server_proxy=use_server_proxy),
        SandboxEndpoint(endpoint="execd.test"),
    )
    try:
        _box(remote)._upload_skill_file(path, content, executable=True)
    finally:
        remote.files._httpx_client.close()
    assert len(requests) == 1


def test_release_mirrors_outputs_for_gateway_download(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from app.gateway.routers.artifacts import _read_artifact_payload

    paths = Paths(base_dir=tmp_path)
    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: paths)
    provider, sdk = _install(monkeypatch)
    try:
        sandbox_id = provider.acquire("thread", user_id="owner")
        box = provider.get(sandbox_id)
        box.write_file("/mnt/user-data/outputs/report.txt", "generated report")
        box.update_file("/mnt/user-data/outputs/charts/result.png", bytes(range(256)))
        provider.release(sandbox_id)

        outputs = paths.sandbox_outputs_dir("thread", user_id="owner")
        assert _read_artifact_payload(outputs / "report.txt", "report.txt", download=True)[0] == "file"
        assert (outputs / "report.txt").read_text(encoding="utf-8") == "generated report"
        assert (outputs / "charts/result.png").read_bytes() == bytes(range(256))
        assert not paths.sandbox_outputs_dir("thread", user_id="other-owner").exists()
        assert provider.acquire("thread", user_id="owner") == sandbox_id
        assert len(sdk.remotes) == 1
    finally:
        provider.shutdown()


@pytest.fixture
def output_sync_provider(monkeypatch, tmp_path):
    paths = Paths(base_dir=tmp_path)
    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: paths)
    provider, sdk = _install(monkeypatch)
    sandbox_id = provider.acquire("thread", user_id="owner")
    yield provider, sdk.remotes[0], sandbox_id, paths.sandbox_outputs_dir("thread", user_id="owner")
    provider.shutdown()


def test_output_sync_refreshes_existing_content_and_keeps_literal_filename(output_sync_provider):
    provider, remote, sandbox_id, outputs = output_sync_provider
    virtual = "/mnt/user-data/outputs/report # 中文.txt"
    remote.file_data[virtual] = b"first version"
    provider.release(sandbox_id)
    assert (outputs / "report # 中文.txt").read_bytes() == b"first version"
    provider.acquire("thread", user_id="owner")
    remote.file_data[virtual] = b"newer version"
    provider.release(sandbox_id)
    assert (outputs / "report # 中文.txt").read_bytes() == b"newer version"
    assert not list(outputs.glob(".opensandbox-sync-*"))


@pytest.mark.parametrize("file_limit", [1, 2])
def test_output_sync_skips_invalid_utf8_record_within_file_budget(output_sync_provider, monkeypatch, caplog, file_limit):
    provider, remote, sandbox_id, outputs = output_sync_provider
    remote.file_data["/mnt/user-data/outputs/report.txt"] = b"valid report"
    listing = b"/mnt/user-data/outputs/\xff\0/mnt/user-data/outputs/report.txt\0"
    monkeypatch.setattr(provider, "_MAX_SYNC_FILES", file_limit)
    monkeypatch.setattr(remote.commands, "run", lambda *args, **kwargs: _execution(stdout=(base64.b64encode(listing).decode(), "__DF_OUTPUT_SYNC__:0:0:0")))
    provider.release(sandbox_id)
    if file_limit == 2:
        assert (outputs / "report.txt").read_bytes() == b"valid report"
    else:
        assert not outputs.exists()
        assert remote.files.calls == []
    assert "non-UTF-8" in caplog.text
    assert sandbox_id in provider._warm_pool


def test_output_sync_refreshes_same_size_edits(output_sync_provider):
    provider, remote, sandbox_id, outputs = output_sync_provider
    remote.file_data["/mnt/user-data/outputs/report.txt"] = b"first"
    provider.release(sandbox_id)
    assert (outputs / "report.txt").read_bytes() == b"first"
    provider.acquire("thread", user_id="owner")
    remote.file_data["/mnt/user-data/outputs/report.txt"] = b"later"
    provider.release(sandbox_id)
    assert (outputs / "report.txt").read_bytes() == b"later"


@pytest.mark.parametrize(
    "names",
    [
        ("Report.txt", "report.txt"),
        ("Charts/report.txt", "charts/report.txt"),
        ("Charts/first.txt", "charts/second.txt"),
        ("nested/Report.txt", "nested/report.txt"),
        ("Charts", "charts/report.txt"),
        ("Résumé.txt", "résumé.txt"),
        ("résumé.txt", "re\u0301sume\u0301.txt"),
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
def test_output_sync_rejects_ambiguous_remote_names_before_copying(output_sync_provider, caplog, names, reverse):
    provider, remote, sandbox_id, outputs = output_sync_provider
    names = names[::-1] if reverse else names
    remote.file_data.update({f"/mnt/user-data/outputs/{name}": f"content {index}".encode() for index, name in enumerate(names)})
    remote.file_data["/mnt/user-data/outputs/safe.txt"] = b"unambiguous report"

    provider.release(sandbox_id)

    assert sorted(path.relative_to(outputs).as_posix() for path in outputs.rglob("*") if path.is_file()) == ["safe.txt"]
    assert (outputs / "safe.txt").read_bytes() == b"unambiguous report"
    assert remote.files.calls == [("read_bytes_stream", "/mnt/user-data/outputs/safe.txt")]
    assert "ambiguous" in caplog.text
    assert sandbox_id in provider._warm_pool


def test_output_sync_collision_preflight_includes_records_beyond_file_limit(output_sync_provider, monkeypatch):
    provider, remote, sandbox_id, outputs = output_sync_provider
    remote.file_data.update(
        {
            "/mnt/user-data/outputs/Report.txt": b"first report",
            "/mnt/user-data/outputs/safe.txt": b"safe report",
            "/mnt/user-data/outputs/report.txt": b"different report",
        }
    )
    monkeypatch.setattr(provider, "_MAX_SYNC_FILES", 2)

    provider.release(sandbox_id)

    assert sorted(path.name for path in outputs.iterdir()) == ["safe.txt"]
    assert remote.files.calls == [("read_bytes_stream", "/mnt/user-data/outputs/safe.txt")]


def test_output_sync_remote_collision_preserves_previous_copy(output_sync_provider):
    provider, remote, sandbox_id, outputs = output_sync_provider
    outputs.mkdir(parents=True)
    (outputs / "Report.txt").write_bytes(b"previous complete report")
    remote.file_data.update({"/mnt/user-data/outputs/Report.txt": b"new upper report", "/mnt/user-data/outputs/report.txt": b"new lower report"})

    provider.release(sandbox_id)

    assert (outputs / "Report.txt").read_bytes() == b"previous complete report"
    assert sorted(path.name for path in outputs.iterdir()) == ["Report.txt"]
    assert remote.files.calls == []


@pytest.mark.parametrize("names", [("Report.txt", "report.txt"), ("Charts/old.txt", "charts/new.txt"), ("Résumé.txt", "résumé.txt"), ("résumé.txt", "re\u0301sume\u0301.txt")])
def test_output_sync_preserves_existing_host_alias(output_sync_provider, names):
    provider, remote, sandbox_id, outputs = output_sync_provider
    existing, incoming = names
    previous = outputs / existing
    previous.parent.mkdir(parents=True)
    previous.write_bytes(b"previous complete report")
    remote.file_data[f"/mnt/user-data/outputs/{incoming}"] = b"different remote report"
    remote.file_data["/mnt/user-data/outputs/safe.txt"] = b"safe report"

    provider.release(sandbox_id)

    assert previous.read_bytes() == b"previous complete report"
    assert sorted(path.relative_to(outputs).as_posix() for path in outputs.rglob("*") if path.is_file()) == sorted([existing, "safe.txt"])
    assert remote.files.calls == [("read_bytes_stream", "/mnt/user-data/outputs/safe.txt")]


def test_output_sync_rejects_alias_planted_during_download(output_sync_provider, monkeypatch):
    provider, remote, sandbox_id, outputs = output_sync_provider
    remote.file_data["/mnt/user-data/outputs/Report.txt"] = b"remote report"
    read_stream = remote.files.read_bytes_stream

    def plant_alias(path):
        (outputs / "report.txt").write_bytes(b"other complete report")
        yield from read_stream(path)

    monkeypatch.setattr(remote.files, "read_bytes_stream", plant_alias)
    provider.release(sandbox_id)

    assert (outputs / "report.txt").read_bytes() == b"other complete report"
    assert sorted(path.name for path in outputs.iterdir()) == ["report.txt"]


def test_output_sync_keeps_distinct_files_in_the_same_directory(output_sync_provider):
    provider, remote, sandbox_id, outputs = output_sync_provider
    remote.file_data.update({"/mnt/user-data/outputs/Charts/first.txt": b"first", "/mnt/user-data/outputs/Charts/second.txt": b"second"})

    provider.release(sandbox_id)

    assert (outputs / "Charts/first.txt").read_bytes() == b"first"
    assert (outputs / "Charts/second.txt").read_bytes() == b"second"


@pytest.mark.parametrize("name", ["con.txt", "PRN", "aux .log", "NUL.bin", "COM9", "lpt1.doc", "COM¹.txt", "LPT²", "CONIN$.txt", "CONOUT$"])
def test_output_destination_rejects_reserved_components_without_deprecated_api(tmp_path, monkeypatch, name):
    from pathlib import PureWindowsPath

    def unavailable(*args):
        raise AssertionError("PureWindowsPath.is_reserved is unavailable")

    monkeypatch.setattr(PureWindowsPath, "is_reserved", unavailable)
    with pytest.raises(ValueError, match="Unsafe"):
        OpenSandboxProvider._output_destination(tmp_path / "outputs", f"/mnt/user-data/outputs/{name}")
    assert not (tmp_path / "outputs").exists()


@pytest.mark.parametrize("name", ["CONSOLE.txt", "COM10.txt", "LPT0", "report # 中文.txt"])
def test_output_destination_accepts_nonreserved_names_without_deprecated_api(tmp_path, monkeypatch, name):
    from pathlib import PureWindowsPath

    def unavailable(*args):
        raise AssertionError("PureWindowsPath.is_reserved is unavailable")

    monkeypatch.setattr(PureWindowsPath, "is_reserved", unavailable)
    outputs = tmp_path / "outputs"
    assert OpenSandboxProvider._output_destination(outputs, f"/mnt/user-data/outputs/{name}") == outputs / name


@pytest.mark.parametrize("remote_path", ["/tmp/outside", "/mnt/user-data/uploads/input.txt", "/mnt/user-data/outputs/../outside", "/mnt/user-data/outputs//bad", "/mnt/user-data/outputs/C:bad", "/mnt/user-data/outputs/NUL.txt"])
def test_output_sync_rejects_unconfined_paths(output_sync_provider, remote_path):
    provider, remote, sandbox_id, outputs = output_sync_provider
    remote.file_data[remote_path] = b"untrusted listing"
    provider.release(sandbox_id)
    assert remote.files.calls == []
    assert not outputs.exists()
    assert sandbox_id in provider._warm_pool


@pytest.mark.parametrize("link_root", [True, False])
def test_output_sync_rejects_host_symlink_components(output_sync_provider, tmp_path, link_root):
    from support.symlinks import symlink_or_skip

    provider, remote, sandbox_id, outputs = output_sync_provider
    outside = tmp_path / "outside"
    outside.mkdir()
    outputs.parent.mkdir(parents=True, exist_ok=True)
    if link_root:
        symlink_or_skip(outputs, outside, target_is_directory=True)
        name = "report.txt"
    else:
        outputs.mkdir()
        symlink_or_skip(outputs / "nested", outside, target_is_directory=True)
        name = "nested/report.txt"
    remote.file_data[f"/mnt/user-data/outputs/{name}"] = b"must not escape"
    provider.release(sandbox_id)
    assert list(outside.iterdir()) == []
    assert remote.files.calls == []


def test_output_sync_transfer_failure_preserves_previous_copy(output_sync_provider, caplog):
    provider, remote, sandbox_id, outputs = output_sync_provider
    outputs.mkdir(parents=True)
    (outputs / "report.txt").write_bytes(b"old complete version")
    remote.file_data["/mnt/user-data/outputs/report.txt"] = b"new version"
    remote.file_error = RuntimeError("temporary file transport failure")
    provider.release(sandbox_id)
    assert (outputs / "report.txt").read_bytes() == b"old complete version"
    assert sandbox_id in provider._warm_pool
    assert "Could not synchronize" in caplog.text


def test_output_sync_failed_replace_cleans_staging(output_sync_provider, monkeypatch):
    provider, remote, sandbox_id, outputs = output_sync_provider
    outputs.mkdir(parents=True)
    (outputs / "report.txt").write_bytes(b"old complete version")
    remote.file_data["/mnt/user-data/outputs/report.txt"] = b"new version"

    def fail_replace(self, target):
        raise PermissionError("destination temporarily open")

    monkeypatch.setattr(Path, "replace", fail_replace)
    provider.release(sandbox_id)
    assert (outputs / "report.txt").read_bytes() == b"old complete version"
    assert sorted(p.name for p in outputs.iterdir()) == ["report.txt"]


def test_output_sync_partial_download_failure_stops_remaining_transfers(output_sync_provider, monkeypatch):
    provider, remote, sandbox_id, outputs = output_sync_provider
    remote.file_data.update({"/mnt/user-data/outputs/first.txt": b"123", "/mnt/user-data/outputs/second.txt": b"456"})
    started = []

    def partial_stream(path):
        started.append(path)
        yield b"123"
        raise OSError("connection failed after receiving bytes")

    monkeypatch.setattr(remote.files, "read_bytes_stream", partial_stream)
    provider.release(sandbox_id)
    assert started == ["/mnt/user-data/outputs/first.txt"]
    assert not (outputs / "first.txt").exists()
    assert not list(outputs.glob(".opensandbox-sync-*"))
    assert sandbox_id in provider._warm_pool


@pytest.mark.parametrize("limit", ["files", "bytes", "listing", "deadline"])
def test_output_sync_is_bounded(output_sync_provider, monkeypatch, caplog, limit):
    provider, remote, sandbox_id, outputs = output_sync_provider
    remote.file_data.update({"/mnt/user-data/outputs/first.txt": b"123", "/mnt/user-data/outputs/second.txt": b"456"})
    if limit == "files":
        monkeypatch.setattr(provider, "_MAX_SYNC_FILES", 1)
    elif limit == "bytes":
        monkeypatch.setattr(provider, "_MAX_SYNC_TOTAL_BYTES", 4)
    elif limit == "listing":
        monkeypatch.setattr(provider, "_MAX_SYNC_LISTING_BYTES", 4)
    else:
        monkeypatch.setattr(provider, "_SYNC_DEADLINE_SECONDS", 1)
        monkeypatch.setattr(
            "deerflow.community.opensandbox.provider.time",
            types.SimpleNamespace(monotonic=iter([0, 2, 2]).__next__, time=time.time),
        )
    provider.release(sandbox_id)
    if limit in {"files", "bytes"}:
        assert (outputs / "first.txt").read_bytes() == b"123"
        assert not (outputs / "second.txt").exists()
    else:
        assert not outputs.exists()
    assert sandbox_id in provider._warm_pool
    assert caplog.records


def test_output_sync_closes_stream_when_single_file_exceeds_cap(output_sync_provider, monkeypatch):
    provider, remote, sandbox_id, outputs = output_sync_provider
    remote.file_data["/mnt/user-data/outputs/large.txt"] = b"123456789"
    monkeypatch.setattr("deerflow.community.opensandbox.provider._MAX_DOWNLOAD_SIZE", 4)
    provider.release(sandbox_id)
    assert not (outputs / "large.txt").exists()
    assert remote.stream_closed


@pytest.mark.parametrize("ticks", [[2], [0, 2]])
def test_bounded_download_deadline_closes_native_stream(monkeypatch, ticks):
    remote = _FakeRemote("remote")
    path = "/mnt/user-data/outputs/report.txt"
    remote.file_data[path] = b"123456789"
    box = _box(remote)
    monkeypatch.setattr("deerflow.community.opensandbox.sandbox.time", types.SimpleNamespace(monotonic=iter(ticks).__next__))
    with pytest.raises(TimeoutError, match="synchronization timed out"):
        box._download_file_bounded(path, max_bytes=100, deadline=1)
    assert remote.stream_closed


@pytest.fixture
def output_sync_shell(output_sync_provider, monkeypatch, tmp_path):
    """Run the production listing pipeline; only rebase the transport paths."""
    provider, remote, sandbox_id, outputs = output_sync_provider
    if os.name == "nt":
        shell = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/bin/bash.exe"
        if not shell.is_file():
            pytest.skip("Git Bash required for real output-listing execution on Windows")
        shell = str(shell)

        def posix_path(path):
            return subprocess.check_output([shell, "-c", 'cygpath -u "$1"', "sh", str(path)], text=True, encoding="utf-8").strip()
    else:
        shell = shutil.which("sh")
        if shell is None:
            pytest.skip("POSIX sh required")
        posix_path = str
    native = tmp_path / "remote-outputs"
    native.mkdir()
    native_root = posix_path(native)
    fake_bin = tmp_path / "sync-bin"
    fake_bin.mkdir()

    def run(command, *, opts=None):
        command = command.replace("/mnt/user-data/outputs", native_root)
        command = f"PATH={shlex.quote(posix_path(fake_bin))}:$PATH; " + command
        proc = subprocess.run([shell, "-c", command], capture_output=True, text=True, encoding="utf-8", check=False, timeout=10)
        stdout = proc.stdout
        if proc.returncode == 0 and "\n__DF_OUTPUT_SYNC__:" in stdout:
            payload, marker = stdout.rstrip("\n").rsplit("\n", 1)
            # The host's native temporary path replaces the remote mount only
            # at this SDK transport boundary; status and filename bytes survive.
            try:
                listing = base64.b64decode("".join(payload.split()), validate=True)
                listing = listing.replace(native_root.encode(), b"/mnt/user-data/outputs")
                stdout = base64.b64encode(listing).decode() + "\n" + marker
            except ValueError:
                pass
        return _execution(stdout=tuple(stdout.split("\n")), stderr=(proc.stderr,), exit_code=proc.returncode)

    monkeypatch.setattr(remote.commands, "run", run)
    return provider, remote, sandbox_id, outputs, native, fake_bin


def test_output_sync_real_shell_handles_empty_and_literal_filenames(output_sync_shell):
    provider, remote, sandbox_id, outputs, native, _ = output_sync_shell
    provider.release(sandbox_id)
    assert not outputs.exists()
    provider.acquire("thread", user_id="owner")
    names = ["中文 # $(echo injected).txt", "nested/result.bin"]
    if os.name != "nt":
        names.append("newline\nand\ttab.txt")
    for name in names:
        payload = bytes(range(256))
        target = native / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        remote.file_data[f"/mnt/user-data/outputs/{name}"] = payload
    provider.release(sandbox_id)
    for name in names:
        assert (outputs / name).read_bytes() == bytes(range(256))


@pytest.mark.parametrize("binary", ["find", "head", "base64", "mktemp"])
def test_output_sync_real_shell_propagates_each_pipeline_failure(output_sync_shell, binary, caplog):
    provider, remote, sandbox_id, outputs, native, fake_bin = output_sync_shell
    (native / "report.txt").write_bytes(b"report")
    remote.file_data["/mnt/user-data/outputs/report.txt"] = b"report"
    failing = fake_bin / binary
    failing.write_text("#!/bin/sh\nexit 127\n", encoding="utf-8")
    failing.chmod(0o755)
    provider.release(sandbox_id)
    assert not outputs.exists()
    assert not remote.files.calls
    assert "listing failed" in caplog.text
    assert sandbox_id in provider._warm_pool


def test_output_sync_real_shell_listing_overflow_never_downloads(output_sync_shell, monkeypatch, caplog):
    provider, remote, sandbox_id, outputs, native, _ = output_sync_shell
    for index in range(30):
        (native / f"file-{index}.txt").write_bytes(b"data")
    monkeypatch.setattr(provider, "_MAX_SYNC_LISTING_BYTES", 16)
    provider.release(sandbox_id)
    assert not outputs.exists()
    assert not remote.files.calls
    assert "listing exceeded" in caplog.text


def test_output_sync_real_shell_rejects_unexpected_sigpipe(output_sync_shell, caplog):
    provider, remote, sandbox_id, outputs, native, fake_bin = output_sync_shell
    remote.file_data["/mnt/user-data/outputs/report.txt"] = b"report"
    failing = fake_bin / "find"
    failing.write_text("#!/bin/sh\nprintf '/mnt/user-data/outputs/report.txt\\0'\nexit 141\n", encoding="utf-8")
    failing.chmod(0o755)
    provider.release(sandbox_id)
    assert not outputs.exists() and not remote.files.calls
    assert "listing failed" in caplog.text


@pytest.mark.parametrize(
    ("case", "warning"),
    [
        ("complete", "traversal errors"),
        ("incomplete", "listing was incomplete"),
        ("oversized", "listing exceeded"),
        ("head_failure", "listing failed"),
        ("encoder_failure", "listing failed"),
        ("find_failure", "listing failed"),
    ],
)
def test_output_sync_real_shell_find_walk_error_preserves_only_complete_listing(output_sync_shell, monkeypatch, caplog, case, warning):
    provider, remote, sandbox_id, outputs, native, fake_bin = output_sync_shell
    remote.file_data["/mnt/user-data/outputs/report.txt"] = b"report"
    find = fake_bin / "find"
    tail = "printf 'unfinished'\n" if case == "incomplete" else ""
    status = 2 if case == "find_failure" else 1
    find.write_text(f"#!/bin/sh\nprintf '/mnt/user-data/outputs/report.txt\\0'\n{tail}echo 'find: entry vanished' >&2\nexit {status}\n", encoding="utf-8")
    find.chmod(0o755)
    if case == "oversized":
        monkeypatch.setattr(provider, "_MAX_SYNC_LISTING_BYTES", 16)
    elif case in {"head_failure", "encoder_failure"}:
        binary = "head" if case == "head_failure" else "base64"
        command = "cat" if binary == "head" else "command -p base64"
        failing = fake_bin / binary
        failing.write_text(f"#!/bin/sh\n{command}\nexit 1\n", encoding="utf-8")
        failing.chmod(0o755)
    provider.release(sandbox_id)
    if case == "complete":
        assert (outputs / "report.txt").read_bytes() == b"report"
    else:
        assert not outputs.exists() and not remote.files.calls
    assert warning in caplog.text
    assert sandbox_id in provider._warm_pool


def test_output_sync_real_shell_does_not_follow_remote_links(output_sync_shell, tmp_path, caplog):
    from support.symlinks import symlink_or_skip

    provider, remote, sandbox_id, outputs, native, _ = output_sync_shell
    outside = tmp_path / "remote-outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"outside")
    symlink_or_skip(native / "linked", outside, target_is_directory=True)
    provider.release(sandbox_id)
    assert not outputs.exists() and not remote.files.calls
    provider.acquire("thread", user_id="owner")
    (native / "linked").unlink()
    native.rmdir()
    symlink_or_skip(native, outside, target_is_directory=True)
    provider.release(sandbox_id)
    assert not outputs.exists() and not remote.files.calls
    assert "listing failed" in caplog.text


def test_reacquire_waits_until_release_output_sync_finishes(output_sync_provider, monkeypatch):
    provider, remote, sandbox_id, outputs = output_sync_provider
    remote.file_data["/mnt/user-data/outputs/report.txt"] = b"report"
    box = provider.get(sandbox_id)
    original = box._download_file_bounded
    started, unblock, acquire_started, acquired = (threading.Event() for _ in range(4))
    errors = []

    def blocked_download(*args, **kwargs):
        started.set()
        assert unblock.wait(10)
        return original(*args, **kwargs)

    original_checkout = provider._acquire_serializer._checkout

    def checked_checkout(key):
        result = original_checkout(key)
        if threading.current_thread().name == "next-turn":
            acquire_started.set()
        return result

    def reacquire():
        try:
            assert provider.acquire("thread", user_id="owner") == sandbox_id
            acquired.set()
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(box, "_download_file_bounded", blocked_download)
    monkeypatch.setattr(provider._acquire_serializer, "_checkout", checked_checkout)
    release = threading.Thread(target=provider.release, args=(sandbox_id,))
    acquire = threading.Thread(target=reacquire, name="next-turn")
    try:
        release.start()
        assert started.wait(10)
        assert sandbox_id not in provider._warm_pool
        acquire.start()
        assert acquire_started.wait(10)
        assert not acquired.is_set()
    finally:
        unblock.set()
        release.join(10)
        if acquire.ident is not None:
            acquire.join(10)
    assert not release.is_alive() and not acquire.is_alive()
    assert not errors and acquired.is_set()
    assert (outputs / "report.txt").read_bytes() == b"report"


@pytest.mark.parametrize("transition", ["shutdown", "reset"])
def test_release_is_noop_when_lifecycle_closes_before_serializer_hold(output_sync_provider, monkeypatch, transition):
    provider, remote, sandbox_id, outputs = output_sync_provider
    original_hold = provider._acquire_serializer.hold

    def close_before_hold(key):
        getattr(provider, transition)()
        return original_hold(key)

    monkeypatch.setattr(provider._acquire_serializer, "hold", close_before_hold)
    provider.release(sandbox_id)
    assert provider.get(sandbox_id) is None
    assert not outputs.exists()


@pytest.mark.parametrize("untrack", [True, False])
def test_release_tolerates_typed_closure_independent_of_message(output_sync_provider, monkeypatch, untrack):
    from deerflow.sandbox import acquire_serialization

    provider, remote, sandbox_id, outputs = output_sync_provider

    def close_before_hold(key):
        if untrack:
            provider.reset()
        raise acquire_serialization.AcquireSerializerClosed("No further scope holders accepted")

    monkeypatch.setattr(provider._acquire_serializer, "hold", close_before_hold)
    if untrack:
        provider.release(sandbox_id)
        assert provider.get(sandbox_id) is None
    else:
        with pytest.raises(acquire_serialization.AcquireSerializerClosed):
            provider.release(sandbox_id)


def test_release_does_not_swallow_unrelated_runtime_error_with_old_closure_message(output_sync_provider, monkeypatch):
    provider, remote, sandbox_id, outputs = output_sync_provider

    def fail_hold(key):
        provider.reset()
        raise RuntimeError("AcquireSerializer is closed")

    monkeypatch.setattr(provider._acquire_serializer, "hold", fail_hold)
    with pytest.raises(RuntimeError, match="AcquireSerializer is closed"):
        provider.release(sandbox_id)


@pytest.mark.parametrize("exit_code", [1, None])
def test_unhealthy_warm_entry_is_destroyed_and_replaced(monkeypatch: pytest.MonkeyPatch, exit_code: int | None) -> None:
    provider, sdk = _install(monkeypatch)
    sandbox_id = provider.acquire("thread-1", user_id="user-1")
    provider.release(sandbox_id)
    sdk.remotes[0].health_exit_code = exit_code
    assert provider.acquire("thread-1", user_id="user-1") == sandbox_id
    assert sdk.remotes[0].destroy_calls == 1
    assert len(sdk.create_calls) == 2
    provider.shutdown()


def test_reset_parks_active_and_shutdown_destroys_active_and_warm(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sdk = _install(monkeypatch)
    active_id = provider.acquire("active", user_id="user")
    warm_id = provider.acquire("warm", user_id="user")
    provider.release(warm_id)
    provider.reset()
    assert provider._sandboxes == {}
    assert {active_id, warm_id} == set(provider._warm_pool)
    provider.shutdown()
    provider.shutdown()
    assert [remote.destroy_calls for remote in sdk.remotes] == [1, 1]
    assert provider._sandboxes == {} and provider._warm_pool == {}


def test_reset_parks_with_monotonic_timestamp_and_reaper_expires_it(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sdk = _install(monkeypatch)
    sandbox_id = provider.acquire("active", user_id="user")
    remote = sdk.remotes[0]
    monkeypatch.setattr(time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(time, "time", lambda: 1_000_000.0)

    provider.reset()
    assert provider._warm_pool[sandbox_id][1] == 100.0

    # This reset path was omitted by #6996. A backwards wall-clock step must not
    # prevent the shared reaper from observing ten elapsed monotonic seconds.
    monkeypatch.setattr(time, "monotonic", lambda: 110.0)
    monkeypatch.setattr(time, "time", lambda: -1_000_000.0)
    provider._reap_expired_warm(idle_timeout=5)

    assert sandbox_id not in provider._warm_pool
    assert remote.destroy_calls == 1
    provider.shutdown()


def test_shutdown_stops_idle_reaper(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(OpenSandboxProvider, "IDLE_CHECK_INTERVAL", 0.01)
    provider, _ = _install(monkeypatch, config={"idle_timeout": 60})
    checker = provider._idle_checker_thread
    provider.shutdown()
    assert provider._idle_checker_stop.is_set()
    assert checker is not None and not checker.is_alive()


def test_execute_forwards_env_timeout_and_combines_streams() -> None:
    remote = _FakeRemote("remote")
    box = _box(remote, default_env={"BASE": "1"})
    # A nonzero exit with non-empty output keeps the authoritative marker
    # (LocalSandbox parity) instead of losing the failure.
    assert box.execute_command("mixed-output", env={"EXTRA": "2"}, timeout=5) == "out-1\nout-2\nerr-1\nExit Code: 7"
    _, opts = remote.commands.calls[-1]
    assert opts is not None
    assert opts.envs == {"BASE": "1", "EXTRA": "2"}
    assert opts.timeout == timedelta(seconds=5)
    assert box.execute_command("result-output") == "stdout\nresult\nstderr"
    assert box.execute_command("silent-failure") == "Command exited with code 9"
    assert box.execute_command("missing-complete") == "Error: OpenSandbox command completed without an exit code: stream ended"


def _command_error_execution(*, error_value: str, exit_code: int | None = None, error_name: str = "CommandExecError", stdout: tuple[str, ...] = (), stderr: tuple[str, ...] = (), result: tuple[str, ...] = ()) -> Any:
    execution = _execution(stdout=stdout, stderr=stderr, result=result, exit_code=exit_code)
    return types.SimpleNamespace(**vars(execution), error=types.SimpleNamespace(name=error_name, value=error_value))


@pytest.mark.parametrize(
    ("stdout", "stderr", "result", "expected_body"),
    [
        ((), (), (), ""),
        (("partial output",), (), (), "partial output\n"),
        (("out-1", "out-2"), ("stderr",), ("result",), "out-1\nout-2\nresult\nstderr\n"),
    ],
)
def test_execute_command_server_side_deadline_appends_exit_marker(stdout: tuple[str, ...], stderr: tuple[str, ...], result: tuple[str, ...], expected_body: str) -> None:
    # The SDK cannot parse this deadline error value as an integer, so it
    # returns an Execution with exit_code=None rather than raising TimeoutError.
    remote = _FakeRemote("remote")
    remote.commands.run = lambda command, opts=None: _command_error_execution(error_value="context deadline exceeded", stdout=stdout, stderr=stderr, result=result)  # type: ignore[method-assign]
    box = _box(remote, sandbox_timeout=timedelta(seconds=60), default_command_timeout=120)

    assert box.execute_command("sleep 9999", timeout=5) == f"{expected_body}Error: command timed out\nExit Code: 124"


@pytest.mark.parametrize("error_value", ["credential lookup failed", "context canceled", "signal: killed", "timeout while starting process", ""])
def test_execute_command_other_missing_exit_codes_are_not_timeouts(error_value: str) -> None:
    remote = _FakeRemote("remote")
    remote.commands.run = lambda command, opts=None: _command_error_execution(error_value=error_value)  # type: ignore[method-assign]
    box = _box(remote, sandbox_timeout=timedelta(seconds=60), default_command_timeout=120)

    assert box.execute_command("true", timeout=5) == f"Error: OpenSandbox command completed without an exit code: CommandExecError: {error_value}"


@pytest.mark.parametrize("exit_code", [-1, 7, 124])
def test_execute_command_numeric_error_events_keep_their_exit_code(exit_code: int) -> None:
    # execd sends ordinary nonzero exits through CommandExecError too. A signal
    # kill is only a deadline when the call lasted as long as the timeout.
    remote = _FakeRemote("remote")
    remote.commands.run = lambda command, opts=None: _command_error_execution(error_value=str(exit_code), exit_code=exit_code, stdout=("partial output",))  # type: ignore[method-assign]
    box = _box(remote, sandbox_timeout=timedelta(seconds=60), default_command_timeout=120)

    assert box.execute_command("exit-or-signal", timeout=5) == f"partial output\nCommandExecError: {exit_code}\nExit Code: {exit_code}"


def test_execute_command_signal_kill_at_the_deadline_reports_a_command_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    # execd release 1.2.1 reports a command deadline as CommandExecError: -1
    # without a cause. The call's own duration is the missing evidence.
    remote = _FakeRemote("remote")
    remote.commands.run = lambda command, opts=None: _command_error_execution(error_value="-1", exit_code=-1, stdout=("partial output",))  # type: ignore[method-assign]
    box = _box(remote, sandbox_timeout=timedelta(seconds=60), default_command_timeout=120)
    monkeypatch.setattr("deerflow.community.opensandbox.sandbox.time", types.SimpleNamespace(monotonic=iter([0.0, 120.4]).__next__))

    assert box.execute_command("sleep 400") == "partial output\nError: command timed out\nExit Code: 124"


def test_execute_command_signal_kill_before_the_deadline_keeps_its_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    remote = _FakeRemote("remote")
    remote.commands.run = lambda command, opts=None: _command_error_execution(error_value="-1", exit_code=-1, stdout=("partial output",))  # type: ignore[method-assign]
    box = _box(remote, sandbox_timeout=timedelta(seconds=60), default_command_timeout=120)
    monkeypatch.setattr("deerflow.community.opensandbox.sandbox.time", types.SimpleNamespace(monotonic=iter([0.0, 0.2]).__next__))

    assert box.execute_command("exit-or-signal", timeout=5) == "partial output\nCommandExecError: -1\nExit Code: -1"


def test_execute_command_command_timeout_error_reports_a_command_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    # execd release 1.3.0-rc.2 names the deadline: CommandTimeout with -1.
    # The name is the cause, so a call that lasted well under the limit still
    # reports 124 (the SDK's own rounding must not turn it into a signal).
    remote = _FakeRemote("remote")
    remote.commands.run = lambda command, opts=None: _command_error_execution(error_value="-1", exit_code=-1, error_name="CommandTimeout", stdout=("partial output",))  # type: ignore[method-assign]
    box = _box(remote, sandbox_timeout=timedelta(seconds=60), default_command_timeout=120)
    monkeypatch.setattr("deerflow.community.opensandbox.sandbox.time", types.SimpleNamespace(monotonic=iter([0.0, 0.2]).__next__))

    assert box.execute_command("sleep 400", timeout=5) == "partial output\nError: command timed out\nExit Code: 124"


@pytest.mark.parametrize("exit_code", [None, 7])
def test_execute_command_deadline_text_on_other_errors_is_not_a_command_timeout(exit_code: int | None) -> None:
    remote = _FakeRemote("remote")
    remote.commands.run = lambda command, opts=None: _command_error_execution(error_value="context deadline exceeded", exit_code=exit_code, error_name="OtherError")  # type: ignore[method-assign]
    box = _box(remote, sandbox_timeout=timedelta(seconds=60), default_command_timeout=120)

    result = box.execute_command("true", timeout=5)
    assert "OtherError: context deadline exceeded" in result
    assert "command timed out" not in result
    assert not result.endswith("Exit Code: 124")


@pytest.mark.parametrize("message", ["", "context deadline exceeded"])
def test_execute_command_transport_exception_is_not_a_shell_timeout(message: str) -> None:
    remote = _FakeRemote("remote")
    remote.command_error = TimeoutError(message)
    box = _box(remote, sandbox_timeout=timedelta(seconds=60), default_command_timeout=120)

    # Even an injected builtin TimeoutError must not turn a provider/renewal
    # failure into an authoritative shell exit. The real SDK wraps this error.
    assert box.execute_command("true", timeout=5) == f"Error: {message}"


def test_operations_renew_remote_lifetime_and_bound_default_commands() -> None:
    remote = _FakeRemote("remote")
    remote.file_data["/mnt/user-data/workspace/note.txt"] = b"note"
    box = _box(
        remote,
        sandbox_timeout=timedelta(seconds=60),
        default_command_timeout=120,
    )

    assert box.execute_command("true") == "(no output)"
    _, opts = remote.commands.calls[-1]
    assert opts is not None and opts.timeout == timedelta(seconds=120)
    assert remote.renew_calls[-1] == timedelta(seconds=150)

    assert box.read_file("/mnt/user-data/workspace/note.txt") == "note"
    assert remote.renew_calls[-1] == timedelta(seconds=60)


def test_short_operation_cannot_shorten_in_flight_command_renewal() -> None:
    remote = _FakeRemote("remote")
    remote.file_data["/mnt/user-data/workspace/note.txt"] = b"note"
    box = _box(
        remote,
        sandbox_timeout=timedelta(seconds=60),
        default_command_timeout=120,
    )
    command_started = threading.Event()
    finish_command = threading.Event()
    file_started = threading.Event()
    short_renew_attempted = threading.Event()
    original_run = remote.commands.run
    original_renew = remote.renew

    def blocking_run(command: str, *, opts: _FakeRunCommandOpts | None = None) -> _Execution:
        command_started.set()
        assert finish_command.wait(timeout=10)
        return original_run(command, opts=opts)

    remote.commands.run = blocking_run  # type: ignore[method-assign]

    def observed_renew(timeout: timedelta) -> None:
        if timeout == timedelta(seconds=60):
            short_renew_attempted.set()
        original_renew(timeout)

    remote.renew = observed_renew  # type: ignore[method-assign]
    command_result: list[str] = []
    file_result: list[str] = []
    command_thread = threading.Thread(target=lambda: command_result.append(box.execute_command("long-command")))

    def read_file() -> None:
        file_started.set()
        file_result.append(box.read_file("/mnt/user-data/workspace/note.txt"))

    file_thread = threading.Thread(target=read_file)
    command_thread.start()
    assert command_started.wait(timeout=10)
    file_thread.start()
    assert file_started.wait(timeout=10)
    assert not short_renew_attempted.wait(timeout=0.1)
    assert file_thread.is_alive()
    assert remote.renew_calls == [timedelta(seconds=150)]

    finish_command.set()
    command_thread.join(timeout=2)
    file_thread.join(timeout=2)
    assert command_result == ["(no output)"]
    assert file_result == ["note"]
    assert remote.renew_calls == [timedelta(seconds=150), timedelta(seconds=60)]


def test_explicit_cleanup_mode_skips_renewal() -> None:
    remote = _FakeRemote("remote")
    box = _box(remote, sandbox_timeout=None)
    assert box.execute_command("true") == "(no output)"
    assert remote.renew_calls == []


@pytest.mark.parametrize("timeout", [0, -1])
def test_execute_rejects_unbounded_or_negative_timeout(timeout: float) -> None:
    remote = _FakeRemote("remote")
    box = _box(remote)
    assert box.execute_command("true", timeout=timeout).startswith("Error: timeout must be positive")
    assert remote.commands.calls == []


def test_execute_rejects_invalid_environment_key() -> None:
    box = _box(_FakeRemote("remote"))
    with pytest.raises(ValueError, match="POSIX"):
        box.execute_command("true", env={"BAD KEY": "x"})


def test_text_binary_append_and_line_ranges() -> None:
    box = _box(_FakeRemote("remote"))
    path = "/mnt/user-data/workspace/note.txt"
    box.write_file(path, "one\ntwo\nthree")
    assert box.read_file(path, 2, 3) == "two\nthree"
    box.write_file(path, "\nfour", append=True)
    assert box.read_file(path) == "one\ntwo\nthree\nfour"
    # A start past EOF comes back empty rather than raising, and a negative
    # start reads from the first line instead of wrapping around.
    assert box.read_file(path, 99) == ""
    assert box.read_file(path, -1) == "one\ntwo\nthree\nfour"
    assert box.read_file(path, end_line=-1) == ""
    binary_path = "/mnt/user-data/outputs/blob.bin"
    box.update_file(binary_path, b"\x00\xffpayload")
    assert box.download_file(binary_path) == b"\x00\xffpayload"


def test_download_rejects_oversize_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("deerflow.community.opensandbox.sandbox._MAX_DOWNLOAD_SIZE", 4)
    remote = _FakeRemote("remote")
    path = "/mnt/user-data/outputs/oversize.bin"
    remote.file_data[path] = b"12345"

    with pytest.raises(OSError) as excinfo:
        _box(remote).download_file(path)

    assert excinfo.value.errno == errno.EFBIG
    assert remote.files.calls == [("read_bytes_stream", path)]
    assert remote.stream_closed


def test_list_glob_and_grep_return_virtual_paths() -> None:
    remote = _FakeRemote("remote")
    remote.grep_duplicate_rows = True
    box = _box(remote)
    box.write_file("/mnt/user-data/workspace/src/a.py", "Needle here\nsecond\n")
    box.write_file("/mnt/user-data/workspace/vendor/b.py", "needle there\n")
    assert box.list_dir("/mnt/user-data/workspace") == [
        "/mnt/user-data/workspace",
        "/mnt/user-data/workspace/src",
        "/mnt/user-data/workspace/src/a.py",
        "/mnt/user-data/workspace/vendor",
        "/mnt/user-data/workspace/vendor/b.py",
    ]
    found, truncated = box.glob("/mnt/user-data/workspace", "src/*.py")
    assert found == ["/mnt/user-data/workspace/src/a.py"]
    assert truncated is False
    matches, truncated = box.grep("/mnt/user-data/workspace", "needle", glob="src/*.py", literal=True)
    assert [(match.path, match.line_number, match.line) for match in matches] == [("/mnt/user-data/workspace/src/a.py", 1, "Needle here")]
    assert truncated is False
    grep_tokens = shlex.split(remote.commands.calls[-1][0])
    assert "--include=*.py" in grep_tokens
    assert "-m101" in grep_tokens

    box.grep("/mnt/user-data/workspace", "needle", glob="src/*.py; echo injected", literal=True)
    unsafe_glob_tokens = shlex.split(remote.commands.calls[-1][0])
    assert "--include=*.py; echo injected" in unsafe_glob_tokens
    assert unsafe_glob_tokens.count("grep") == 2
    # The fallback runs only on the primary's status 2, and the primary's
    # status is kept otherwise so a missing grep (127) is not "no matches".
    assert 'status=$?; if [ "$status" -eq 2 ]; then' in remote.commands.calls[-1][0]
    assert '(exit "$status")' in remote.commands.calls[-1][0]
    fallback_tokens = unsafe_glob_tokens[unsafe_glob_tokens.index("grep", unsafe_glob_tokens.index("grep") + 1) :]
    assert not any(token.startswith("--include=") or token.startswith("-m") for token in fallback_tokens)


def test_search_rejects_non_positive_limits_and_negative_depth() -> None:
    remote = _FakeRemote("remote")
    box = _box(remote)
    with pytest.raises(ValueError, match="max_depth"):
        box.list_dir("/mnt/user-data/workspace", max_depth=-1)
    with pytest.raises(ValueError, match="max_results"):
        box.glob("/mnt/user-data/workspace", "*", max_results=0)
    with pytest.raises(ValueError, match="max_results"):
        box.grep("/mnt/user-data/workspace", "text", max_results=-1)
    assert remote.commands.calls == []


@pytest.mark.parametrize(
    "path",
    ["", "relative.txt", "/mnt/user-data/../etc/passwd", "\\mnt\\user-data\\..\\etc\\passwd"],
)
def test_path_guard_rejects_unsafe_paths(path: str) -> None:
    box = _box(_FakeRemote("remote"))
    with pytest.raises((ValueError, PermissionError)):
        box.read_file(path)


def test_download_rejects_outside_virtual_prefix_before_sdk_call() -> None:
    remote = _FakeRemote("remote")
    box = _box(remote)
    with pytest.raises(PermissionError):
        box.download_file("/etc/passwd")
    assert remote.files.calls == []


@pytest.mark.parametrize("line_range", [{}, {"start_line": 2, "end_line": 3}])
def test_missing_file_api_404_raises_file_not_found_without_evicting(caplog: pytest.LogCaptureFixture, line_range: dict) -> None:
    # Same contract as LocalSandbox: the read-before-write gate and read_file tell "missing" from "unreadable" by the
    # exception type, and a file an agent is about to create is not an error worth an ERROR log line.
    invalidated: list[tuple[str, str]] = []
    remote = _FakeRemote("remote")
    remote.file_error = _TerminalApiError("file not found", status_code=404)
    box = _box(remote, on_terminal_failure=lambda sandbox_id, reason: invalidated.append((sandbox_id, reason)))
    with caplog.at_level(logging.DEBUG), pytest.raises(FileNotFoundError, match="/mnt/user-data/workspace/missing.txt") as raised:
        box.read_file("/mnt/user-data/workspace/missing.txt", **line_range)
    assert raised.value.__cause__ is remote.file_error
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert invalidated == []


def test_unreadable_file_still_returns_the_error_string(caplog: pytest.LogCaptureFixture) -> None:
    remote = _FakeRemote("remote")
    remote.file_error = _TerminalApiError("internal error", status_code=500)
    box = _box(remote)
    with caplog.at_level(logging.ERROR):
        content = box.read_file("/mnt/user-data/workspace/x.txt")
    assert content.startswith("Error:")
    assert isinstance(content, ReadFailureText)
    assert any("Failed to read OpenSandbox file" in record.getMessage() for record in caplog.records)


def test_terminal_renewal_failure_evicts_before_operation() -> None:
    invalidated: list[tuple[str, str]] = []
    remote = _FakeRemote("remote")
    remote.renew_error = _TerminalApiError("sandbox expired")
    box = _box(
        remote,
        sandbox_timeout=timedelta(minutes=5),
        on_terminal_failure=lambda sandbox_id, reason: invalidated.append((sandbox_id, reason)),
    )
    assert box.execute_command("true") == "Error: sandbox expired"
    assert invalidated == [("sandbox-id", "sandbox expired")]
    assert remote.commands.calls == []


def test_renewal_404_on_read_reports_the_dead_sandbox_not_a_missing_file() -> None:
    # A renewal 404 means the sandbox expired server-side: evict it and keep its error, so neither read_file's
    # not_found answer nor the read-before-write gate mistakes a dead sandbox for a file that doesn't exist yet.
    invalidated: list[tuple[str, str]] = []
    remote = _FakeRemote("remote")
    remote.renew_error = _TerminalApiError("sandbox expired")
    box = _box(
        remote,
        sandbox_timeout=timedelta(minutes=5),
        on_terminal_failure=lambda sandbox_id, reason: invalidated.append((sandbox_id, reason)),
    )
    assert box.read_file("/mnt/user-data/workspace/notes.md") == "Error: sandbox expired"
    assert invalidated == [("sandbox-id", "sandbox expired")]
    assert remote.files.calls == []


def test_renewal_404_on_append_raises_instead_of_starting_an_empty_file() -> None:
    remote = _FakeRemote("remote")
    remote.renew_error = _TerminalApiError("sandbox expired")
    box = _box(remote, sandbox_timeout=timedelta(minutes=5))
    with pytest.raises(_TerminalApiError, match="sandbox expired"):
        box.write_file("/mnt/user-data/workspace/notes.md", "more", append=True)
    assert remote.files.calls == []


def test_terminal_error_evicts_active_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sdk = _install(monkeypatch)
    sandbox_id = provider.acquire("thread-1", user_id="user-1")
    box = provider.get(sandbox_id)
    assert box is not None
    sdk.remotes[0].command_error = _TerminalApiError("sandbox is gone")
    assert box.execute_command("true") == "Error: sandbox is gone"
    assert provider.get(sandbox_id) is None
    assert sdk.remotes[0].destroy_calls == 1
    provider.shutdown()


@pytest.mark.parametrize("warm", [False, True], ids=["active", "warm"])
def test_late_terminal_failure_cannot_evict_replacement(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, warm: bool) -> None:
    paths = Paths(base_dir=tmp_path)
    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: paths)
    provider, sdk = _install(monkeypatch)
    try:
        sandbox_id = provider.acquire("thread-1", user_id="user-1")
        old = provider.get(sandbox_id)
        assert isinstance(old, OpenSandboxSandbox)
        notify = old._on_terminal_failure
        assert notify is not None
        notification_started = threading.Event()
        resume_notification = threading.Event()
        notification_delivered = threading.Event()

        def delay_notification(failed_id: str, reason: str) -> None:
            # The adapter has released its operation lock when it calls us.
            delayed = threading.current_thread() is worker
            if delayed:
                notification_started.set()
                if not resume_notification.wait(10):
                    return
            notify(failed_id, reason)
            if delayed:
                notification_delivered.set()

        monkeypatch.setattr(old, "_on_terminal_failure", delay_notification)
        old_remote = sdk.remotes[0]
        old_remote.command_error = _TerminalApiError("old command endpoint is gone", status_code=404)
        results: list[str] = []
        worker = threading.Thread(target=lambda: results.append(old.execute_command("true")))
        worker.start()
        try:
            assert notification_started.wait(10)
            old_remote.renew_error = _TerminalApiError("old sandbox expired", status_code=410)
            assert provider.acquire("thread-1", user_id="user-1") == sandbox_id
            replacement = provider.get(sandbox_id)
            assert isinstance(replacement, OpenSandboxSandbox)
            assert replacement.id == old.id == sandbox_id
            assert replacement.remote_id != old.remote_id
            if warm:
                provider.release(sandbox_id)
                assert provider.get(sandbox_id) is None
        finally:
            resume_notification.set()
            worker.join(10)

        assert not worker.is_alive()
        assert notification_delivered.is_set()
        assert results == ["Error: old command endpoint is gone"]
        assert [remote.destroy_calls for remote in sdk.remotes] == [1, 0]
        if not warm:
            assert provider.get(sandbox_id) is replacement
            assert replacement.execute_command("true") == "(no output)"
        assert provider.acquire("thread-1", user_id="user-1") == sandbox_id
        assert provider.get(sandbox_id) is replacement
        assert len(sdk.create_calls) == 2
    finally:
        provider.shutdown()


def test_terminal_error_evicts_current_warm_sandbox(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    paths = Paths(base_dir=tmp_path)
    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: paths)
    provider, sdk = _install(monkeypatch)
    try:
        sandbox_id = provider.acquire("thread-1", user_id="user-1")
        box = provider.get(sandbox_id)
        assert box is not None
        provider.release(sandbox_id)
        assert sandbox_id in provider._warm_pool
        assert sdk.remotes[0].destroy_calls == 0

        sdk.remotes[0].command_error = _TerminalApiError("warm sandbox is gone")
        assert box.execute_command("true") == "Error: warm sandbox is gone"
        assert sandbox_id not in provider._warm_pool
        assert sdk.remotes[0].destroy_calls == 1
        assert provider.acquire("thread-1", user_id="user-1") == sandbox_id
        assert provider.get(sandbox_id) is not box
        assert len(sdk.create_calls) == 2
    finally:
        provider.shutdown()


def test_concurrent_same_scope_acquire_creates_once(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sdk = _install(monkeypatch)
    original_create = sdk.create
    started = threading.Event()

    def slow_create(image: str, **kwargs: Any) -> _FakeRemote:
        started.set()
        time.sleep(0.05)
        return original_create(image, **kwargs)

    sdk.create = slow_create  # type: ignore[method-assign]
    results: list[str] = []

    first = threading.Thread(target=lambda: results.append(provider.acquire("thread", user_id="user")))
    second = threading.Thread(target=lambda: results.append(provider.acquire("thread", user_id="user")))
    first.start()
    assert started.wait(timeout=10)
    second.start()
    first.join(timeout=2)
    second.join(timeout=2)
    assert len(results) == 2 and results[0] == results[1]
    assert len(sdk.create_calls) == 1
    provider.shutdown()


@pytest.mark.asyncio
async def test_cancelled_acquire_async_serializes_retry_behind_abandoned_body(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cancelled acquire_async abandons the body thread, not the lock.

    Regression test (#4741): the serializer hold must follow the abandoned
    body to completion, so a retry for the same scope serializes behind it
    instead of overlapping it and creating a duplicate, untracked remote.
    """
    provider, sdk = _install(monkeypatch)
    started = threading.Event()
    release = threading.Event()
    original_create = sdk.create

    def blocking_create(image: str, **kwargs: Any) -> _FakeRemote:
        started.set()
        assert release.wait(timeout=10)
        return original_create(image, **kwargs)

    sdk.create = blocking_create  # type: ignore[method-assign]

    first = asyncio.create_task(provider.acquire_async("thread", user_id="user"))
    assert await asyncio.to_thread(started.wait, 10)  # body is blocked inside create()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    release.set()  # abandoned body runs to completion and registers
    second = await provider.acquire_async("thread", user_id="user")

    expected_id = provider._sandbox_id("thread", "user")
    assert len(sdk.create_calls) == 1  # no duplicate remote sandbox
    assert second == expected_id
    assert provider._thread_sandboxes[provider._thread_key("thread", "user")] == expected_id
    provider.shutdown()


def test_sandbox_id_matches_shared_identity():
    from deerflow.sandbox.identity import derive_sandbox_scope_token

    assert OpenSandboxProvider._sandbox_id("t-1", "u-1") == derive_sandbox_scope_token(user_id="u-1", thread_id="t-1")
    assert OpenSandboxProvider._sandbox_id("t-1", "") == derive_sandbox_scope_token(user_id="", thread_id="t-1")


def test_list_dir_raises_when_find_returns_no_entries() -> None:
    remote = _FakeRemote("remote")
    box = _box(remote)

    with pytest.raises(FileNotFoundError):
        box.list_dir("/mnt/user-data/missing")


def test_list_dir_raises_oserror_when_find_exit_is_not_missing_path() -> None:
    # find exit 1 is "start point absent"; 127 (no binary) must not look missing.
    box = _box(_FakeRemote("remote"))
    box._run = lambda *args, **kwargs: _execution(exit_code=127)

    with pytest.raises(OSError, match="exited with code 127"):
        box.list_dir("/mnt/user-data/workspace")


def test_list_dir_and_glob_preserve_trailing_space_in_filename() -> None:
    # "notes.txt " (trailing space) is a legal Linux filename; find prints it
    # verbatim, one entry per line, so a per-line strip() corrupts the name.
    remote = _FakeRemote("remote")
    box = _box(remote)
    box.write_file("/mnt/user-data/workspace/notes.txt ", "payload")

    assert "/mnt/user-data/workspace/notes.txt " in box.list_dir("/mnt/user-data/workspace")

    found, truncated = box.glob("/mnt/user-data/workspace", "notes*")
    assert found == ["/mnt/user-data/workspace/notes.txt "]
    assert truncated is False


# ── Remote grep/glob failure contract against a real POSIX sh (#5376) ─────────


def _rs_box(tmp_path, monkeypatch, failing: str | None = None) -> OpenSandboxSandbox:
    box = _box(_FakeRemote("remote"))
    shell_env = remote_search_env(tmp_path, failing)

    def run(command: str, *, env=None, timeout=None) -> _Execution:
        # ``sh -c`` (not ``-lc``) keeps a login profile from overriding the fake PATH.
        proc = subprocess.run(["sh", "-c", command], capture_output=True, text=True, env=shell_env, check=False)
        return _execution(stdout=(proc.stdout,), stderr=(proc.stderr,) if proc.stderr else (), exit_code=proc.returncode)

    monkeypatch.setattr(box, "_run", run)
    return box


class TestRemoteSearch(RemoteSearchContract):
    make_sandbox = staticmethod(_rs_box)


@requires_search_tools
@pytest.mark.parametrize(("entries", "truncated"), [(50, False), (51, True)])
def test_remote_grep_reports_single_file_overflow(tmp_path, monkeypatch, entries, truncated) -> None:
    # The shell command must retain one more match per file than the caller's
    # cap. Otherwise 51 matches in this single file look complete at a cap of
    # 50 because the raw-output cap is not reached.
    source = tmp_path / "src.py"
    source.write_text("needle\n" * entries, encoding="utf-8")

    matches, reported = _rs_box(tmp_path, monkeypatch).grep(str(tmp_path), "needle", max_results=50)

    assert len(matches) == 50
    assert reported is truncated
