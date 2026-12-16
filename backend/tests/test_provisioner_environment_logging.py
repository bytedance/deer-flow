"""sandbox.environment trims must be visible in logs at both stages (#9295)."""

from __future__ import annotations

import hashlib
import logging
from types import SimpleNamespace

import requests

from deerflow.community.aio_sandbox import remote_backend as remote_backend_mod
from deerflow.community.aio_sandbox.remote_backend import RemoteSandboxBackend, operator_provisioner_environment

BACKEND_LOGGER = remote_backend_mod.__name__


class _StubResponse:
    status_code = 200

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return {"sandbox_id": "sandbox-1", "sandbox_url": "http://k3s:31001"}


def _provision_records(caplog) -> list:
    return [r for r in caplog.records if "sandbox.provision_requested" in r.getMessage()]


def _backend(environment: dict[str, str]) -> RemoteSandboxBackend:
    return RemoteSandboxBackend("http://provisioner:8002", environment=environment)


def test_backend_create_records_dropped_keys_without_values(caplog, monkeypatch) -> None:
    backend = _backend({"AIO_BASH_MAX_SESSIONS": "80", "LOG_LEVEL": "debug", "HTTP_PROXY": "http://proxy:3128"})
    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: _StubResponse())

    with caplog.at_level(logging.INFO, logger=BACKEND_LOGGER):
        backend._provisioner_create("thread-1", "sandbox-1")

    (record,) = _provision_records(caplog)
    message = record.getMessage()
    assert "stage=backend" in message
    assert "sandbox_id=sandbox-1" in message
    assert "env.count=3" in message
    assert "env.applied=2" in message
    assert "dropped_keys=AIO_BASH_MAX_SESSIONS" in message
    # Split the digest off before the value-exclusion checks: a hex digest can
    # legitimately contain "80", so a substring check over the whole line
    # would collide with it.
    record_fields, _, keys_hash = message.rpartition("keys_hash=")
    assert "80" not in record_fields
    assert "http://proxy:3128" not in record_fields
    assert keys_hash == hashlib.sha256(b"HTTP_PROXY\nLOG_LEVEL").hexdigest()[:16]


def test_no_drop_records_at_debug_with_empty_dropped_keys(caplog, monkeypatch) -> None:
    backend = _backend({"LOG_LEVEL": "debug"})
    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: _StubResponse())

    with caplog.at_level(logging.DEBUG, logger=BACKEND_LOGGER):
        backend._provisioner_create("thread-1", "sandbox-1")

    (record,) = _provision_records(caplog)
    assert record.levelno == logging.DEBUG
    message = record.getMessage()
    assert "env.count=1" in message
    assert "env.applied=1" in message
    assert "dropped_keys= keys_hash=" in message


def test_trim_helper_and_backend_init_do_not_log_a_request(caplog) -> None:
    # Start-up validation / backend construction must not emit a
    # provision_requested record for a request that never happened.
    with caplog.at_level(logging.DEBUG, logger=BACKEND_LOGGER):
        forwarded = operator_provisioner_environment({"AIO_BASH_MAX_SESSIONS": "80", "LOG_LEVEL": "debug"})
        _backend({"AIO_BASH_MAX_SESSIONS": "80", "LOG_LEVEL": "debug"})

    assert forwarded == {"LOG_LEVEL": "debug"}
    assert _provision_records(caplog) == []


def test_provisioner_trim_records_dropped_keys_without_values(caplog, provisioner_module) -> None:
    # A direct/custom caller that skips the Gateway trim still gets the record.
    with caplog.at_level(logging.INFO, logger=provisioner_module.logger.name):
        pod = provisioner_module._build_pod(
            "sandbox-1",
            "thread-1",
            max_bash_sessions=80,
            environment={"AIO_BASH_MAX_SESSIONS": "80", "LOG_LEVEL": "debug"},
        )

    env_names = [var.name for var in pod.spec.containers[0].env or []]
    assert env_names.count("AIO_BASH_MAX_SESSIONS") == 1
    assert "LOG_LEVEL" in env_names
    (record,) = _provision_records(caplog)
    message = record.getMessage()
    assert "stage=provisioner" in message
    assert "sandbox_id=sandbox-1" in message
    assert "env.count=2" in message
    # env.applied covers the Pod's full env, including the dedicated
    # AIO_BASH_MAX_SESSIONS entry, not just the forwarded operator entries.
    assert "env.applied=2" in message
    assert "dropped_keys=AIO_BASH_MAX_SESSIONS" in message
    record_fields, _, keys_hash = message.rpartition("keys_hash=")
    assert "80" not in record_fields
    # Same hash input as the backend stage (sorted non-reserved operator
    # keys), so both records for one create correlate by keys_hash.
    assert keys_hash == hashlib.sha256(b"LOG_LEVEL").hexdigest()[:16]


def test_keys_hash_is_stable_for_same_key_set(caplog, monkeypatch) -> None:
    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: _StubResponse())

    with caplog.at_level(logging.DEBUG, logger=BACKEND_LOGGER):
        _backend({"B_KEY": "1", "A_KEY": "2"})._provisioner_create("thread-1", "sandbox-1")
        _backend({"A_KEY": "3", "B_KEY": "4"})._provisioner_create("thread-1", "sandbox-2")

    hashes = [r.getMessage().rsplit("keys_hash=", 1)[1] for r in _provision_records(caplog)]
    assert len(hashes) == 2
    assert hashes[0] == hashes[1]


def _provider_backend(monkeypatch, environment: dict[str, str], max_running: int = 3):
    """Run _load_config + _create_backend against a stub app config.

    Going through _create_backend (not constructing RemoteSandboxBackend
    from loaded["operator_environment"] directly) is the point: if the
    production wiring regressed to passing the full "environment" map,
    these tests must fail.
    """
    from deerflow.community.aio_sandbox import aio_sandbox_provider as provider_mod

    sandbox = SimpleNamespace(
        environment=environment,
        image=None,
        port=None,
        container_prefix=None,
        mounts=[],
        network=SimpleNamespace(model_dump=lambda: {}),
        ownership=None,
        provisioner_url="http://provisioner:8002",
        provisioner_api_key="",
        skills_container_path=None,
        idle_timeout=None,
        auto_restart=True,
        bash_command_timeout=None,
    )
    config = SimpleNamespace(sandbox=sandbox, subagent_runtime=SimpleNamespace(max_running=max_running))
    monkeypatch.setattr(provider_mod, "get_app_config", lambda: config)
    provider = object.__new__(provider_mod.AioSandboxProvider)
    provider._config = provider._load_config()
    return provider._config, provider._create_backend()


def test_provider_generated_capacity_defaults_are_not_dropped_operator_keys(caplog, monkeypatch) -> None:
    # Empty operator environment: _load_config injects AIO_BASH_MAX_SESSIONS
    # into "environment", but the backend must see the operator map, so the
    # record is count == applied == 0 with no dropped keys at DEBUG.
    loaded, backend = _provider_backend(monkeypatch, {})
    assert loaded["environment"]["AIO_BASH_MAX_SESSIONS"] == "50"
    assert loaded["operator_environment"] == {}
    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: _StubResponse())
    with caplog.at_level(logging.DEBUG, logger=BACKEND_LOGGER):
        backend._provisioner_create("thread-1", "sandbox-1")

    (record,) = _provision_records(caplog)
    assert record.levelno == logging.DEBUG
    message = record.getMessage()
    assert "env.count=0" in message
    assert "env.applied=0" in message
    assert "dropped_keys= keys_hash=" in message


def test_provider_capacity_defaults_do_not_pollute_allowed_operator_keys(caplog, monkeypatch) -> None:
    # Only an allowed key configured, with subagent headroom forcing a
    # provider-generated MAX_SHELL_SESSIONS as well: still no dropped keys.
    loaded, backend = _provider_backend(monkeypatch, {"LOG_LEVEL": "debug"}, max_running=12)
    assert loaded["environment"]["MAX_SHELL_SESSIONS"] == str(loaded["required_shell_sessions"])
    assert loaded["operator_environment"] == {"LOG_LEVEL": "debug"}
    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: _StubResponse())
    with caplog.at_level(logging.DEBUG, logger=BACKEND_LOGGER):
        backend._provisioner_create("thread-1", "sandbox-1")

    (record,) = _provision_records(caplog)
    assert record.levelno == logging.DEBUG
    message = record.getMessage()
    assert "env.count=1" in message
    assert "env.applied=1" in message
    assert "dropped_keys= keys_hash=" in message
