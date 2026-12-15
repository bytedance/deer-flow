"""sandbox.environment trims must be visible in logs at both stages (#9295)."""

from __future__ import annotations

import logging

import requests

from deerflow.community.aio_sandbox import remote_backend as remote_backend_mod
from deerflow.community.aio_sandbox.remote_backend import RemoteSandboxBackend, operator_provisioner_environment


def test_backend_trim_records_dropped_keys_without_values(caplog) -> None:
    with caplog.at_level(logging.INFO):
        forwarded = operator_provisioner_environment(
            {"AIO_BASH_MAX_SESSIONS": "80", "LOG_LEVEL": "debug", "HTTP_PROXY": "http://proxy:3128"}
        )

    assert forwarded == {"LOG_LEVEL": "debug", "HTTP_PROXY": "http://proxy:3128"}
    (record,) = [r for r in caplog.records if "sandbox.provision_requested" in r.getMessage()]
    message = record.getMessage()
    assert "stage=backend" in message
    assert "env.count=3" in message
    assert "env.applied=2" in message
    assert "dropped_keys=AIO_BASH_MAX_SESSIONS" in message
    assert "keys_hash=" in message
    assert "80" not in message
    assert "http://proxy:3128" not in message


def test_no_drop_records_at_debug_with_empty_dropped_keys(caplog) -> None:
    with caplog.at_level(logging.DEBUG):
        operator_provisioner_environment({"LOG_LEVEL": "debug"})

    (record,) = [r for r in caplog.records if "sandbox.provision_requested" in r.getMessage()]
    assert record.levelno == logging.DEBUG
    message = record.getMessage()
    assert "env.count=1" in message
    assert "env.applied=1" in message
    assert "dropped_keys= keys_hash=" in message


def test_provisioner_trim_records_dropped_keys_without_values(caplog, provisioner_module) -> None:
    # A direct/custom caller that skips the Gateway trim still gets the record.
    with caplog.at_level(logging.INFO):
        pod = provisioner_module._build_pod(
            "sandbox-1",
            "thread-1",
            environment={"AIO_BASH_MAX_SESSIONS": "80", "LOG_LEVEL": "debug"},
        )

    env_names = [var.name for var in pod.spec.containers[0].env or []]
    assert "AIO_BASH_MAX_SESSIONS" not in env_names
    assert "LOG_LEVEL" in env_names
    (record,) = [r for r in caplog.records if "sandbox.provision_requested" in r.getMessage()]
    message = record.getMessage()
    assert "stage=provisioner" in message
    assert "env.count=2" in message
    assert "env.applied=1" in message
    assert "dropped_keys=AIO_BASH_MAX_SESSIONS" in message
    assert "80" not in message


def test_keys_hash_is_stable_for_same_key_set(caplog) -> None:
    with caplog.at_level(logging.DEBUG):
        operator_provisioner_environment({"B_KEY": "1", "A_KEY": "2"})
        operator_provisioner_environment({"A_KEY": "3", "B_KEY": "4"})

    hashes = [
        r.getMessage().rsplit("keys_hash=", 1)[1]
        for r in caplog.records
        if "sandbox.provision_requested" in r.getMessage()
    ]
    assert len(hashes) == 2
    assert hashes[0] == hashes[1]


def test_stage_label_distinguishes_startup_validation(caplog) -> None:
    with caplog.at_level(logging.INFO):
        operator_provisioner_environment({"AIO_BASH_MAX_SESSIONS": "80"}, stage="startup-validation")

    (record,) = [r for r in caplog.records if "sandbox.provision_requested" in r.getMessage()]
    assert "stage=startup-validation" in record.getMessage()
