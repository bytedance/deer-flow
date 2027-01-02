"""Tests for the two-Gateway local harness (``scripts/dev_multi_instance.{sh,py}``).

The shell entry point owns containers and processes; the Python helper owns the
parts that decide whether the pair can start at all. The key contract pinned
here: the generated ``config.yaml`` passes the *real* multi-instance startup
gate (``app.gateway.deps._enforce_postgres_for_multi_worker``) for any base
config, while leaving the developer's other sections untouched.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from support.shell import require_script_bash

from app.gateway.deps import _enforce_postgres_for_multi_worker, _validate_memory_retrieval_index
from deerflow.config.app_config import AppConfig
from deerflow.config.deployment_config import MULTI_INSTANCE_ENV_VAR, multi_instance_declaration
from deerflow.sandbox.catalog import get_builtin_sandbox_descriptors

REPO_ROOT = Path(__file__).resolve().parents[2]
HELPER_PATH = REPO_ROOT / "scripts" / "dev_multi_instance.py"
SHELL_PATH = REPO_ROOT / "scripts" / "dev_multi_instance.sh"

_spec = importlib.util.spec_from_file_location("deerflow_dev_multi_instance", HELPER_PATH)
assert _spec is not None and _spec.loader is not None
mi = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = mi  # dataclasses resolve string annotations through sys.modules
_spec.loader.exec_module(mi)

DATABASE_URL = "postgresql://deerflow:secret@127.0.0.1:55432/deerflow"
REDIS_URL = "redis://127.0.0.1:56379/0"


@pytest.fixture(autouse=True)
def _isolated_gate_env(monkeypatch):
    """The gate also reads worker-count and declaration variables from the shell."""
    for name in ("GATEWAY_WORKERS", "WEB_CONCURRENCY", MULTI_INSTANCE_ENV_VAR, "DEER_FLOW_STREAM_BRIDGE_REDIS_URL", mi.RETRIEVAL_INDEX_ENV_VAR):
        monkeypatch.delenv(name, raising=False)


SANDBOX_PREFIX = "deer-flow-mi-0123456789-sandbox"
LOCAL_SANDBOX = next(provider for provider in get_builtin_sandbox_descriptors() if provider.id == "local")
REGISTERED_LOCAL_USES = (LOCAL_SANDBOX.id, LOCAL_SANDBOX.factory, *LOCAL_SANDBOX.class_path_aliases)


def _overlay(base: dict, **kwargs):
    return mi.build_multi_instance_config(base, database_url=DATABASE_URL, redis_url=REDIS_URL, sandbox_container_prefix=SANDBOX_PREFIX, **kwargs)


# ---------------------------------------------------------------------------
# Overlay semantics
# ---------------------------------------------------------------------------


def test_overlay_sets_every_multi_instance_prerequisite():
    config, _notes = _overlay({})

    assert config["deployment"]["multi_instance"] is True
    assert config["database"]["backend"] == "postgres"
    assert config["database"]["postgres_url"] == DATABASE_URL
    assert config["run_events"]["backend"] == "db"
    assert config["run_ownership"]["heartbeat_enabled"] is True
    assert config["stream_bridge"] == {"type": "redis", "redis_url": REDIS_URL}
    # One shared file, a per-process index directory chosen by the environment.
    assert config["memory"]["backend_config"]["retrieval_index_path"] == f"${mi.RETRIEVAL_INDEX_ENV_VAR}"


def test_overlay_preserves_unrelated_base_sections_without_mutating_the_base():
    base = {
        "config_version": 57,
        "models": [{"name": "m1", "use": "langchain_openai:ChatOpenAI", "model": "gpt-x"}],
        "tools": [{"name": "web_search", "use": "deerflow.community.ddg_search.tools:web_search_tool"}],
        "database": {"backend": "sqlite", "sqlite_dir": ".deer-flow/data", "pool_recycle": 120},
        "run_ownership": {"lease_seconds": 15, "grace_seconds": 5, "heartbeat_enabled": False},
        "run_events": {"backend": "memory", "max_trace_content": 2048},
        "memory": {"enabled": True, "backend_config": {"debounce_seconds": 5, "storage_path": ""}},
        "scheduler": {"enabled": False, "multi_instance": False},
    }
    snapshot = yaml.safe_dump(base)

    config, _notes = _overlay(base)

    assert yaml.safe_dump(base) == snapshot, "the base mapping must not be mutated"
    assert config["config_version"] == 57
    assert config["models"] == base["models"]
    assert config["tools"] == base["tools"]
    assert config["database"]["pool_recycle"] == 120
    assert config["run_ownership"]["lease_seconds"] == 15
    assert config["run_ownership"]["grace_seconds"] == 5
    assert config["run_events"]["max_trace_content"] == 2048
    assert config["memory"]["backend_config"]["debounce_seconds"] == 5
    # A disabled scheduler is left alone.
    assert config["scheduler"] == {"enabled": False, "multi_instance": False}


def test_overlay_neutralizes_settings_the_gate_refuses():
    base = {
        "tools": [
            {"name": "web_search", "use": "deerflow.community.ddg_search.tools:web_search_tool"},
            {"name": "browser_navigate", "use": "deerflow.community.browser_automation.tools:browser_navigate_tool"},
            {"name": "browser_click", "use": "deerflow.community.browser_automation.tools:browser_click_tool"},
        ],
        "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider", "ownership": {"type": "memory"}},
        "scheduler": {"enabled": True},
        "checkpointer": {"type": "sqlite", "connection_string": "checkpoints.db"},
        "channels": {
            "langgraph_url": "http://localhost:8001/api",
            "session": {"assistant_id": "lead_agent"},
            "telegram": {"enabled": True, "bot_token": "$TELEGRAM_BOT_TOKEN"},
            "slack": {"enabled": False},
        },
    }

    config, notes = _overlay(base)

    assert [tool["name"] for tool in config["tools"]] == ["web_search"]
    assert config["sandbox"]["ownership"] == {"type": "redis", "redis_url": REDIS_URL}
    assert config["sandbox"]["use"] == "deerflow.sandbox.local:LocalSandboxProvider"
    assert "container_prefix" not in config["sandbox"], "only the local AIO provider names containers"
    assert config["scheduler"] == {"enabled": True, "multi_instance": True}
    assert "checkpointer" not in config
    assert config["channels"]["telegram"]["enabled"] is False
    assert config["channels"]["telegram"]["bot_token"] == "$TELEGRAM_BOT_TOKEN"
    assert config["channels"]["slack"]["enabled"] is False
    assert config["channels"]["langgraph_url"] == "http://localhost:8001/api"
    joined = "\n".join(notes)
    for fragment in ("browser_navigate", "sandbox.ownership", "scheduler.multi_instance", "checkpointer", "telegram"):
        assert fragment in joined


def test_overlay_keeps_channels_when_asked():
    config, _notes = _overlay({"channels": {"telegram": {"enabled": True}}}, keep_channels=True)

    assert config["channels"]["telegram"]["enabled"] is True


@pytest.mark.parametrize("keep_channels", [False, True])
def test_overlay_handles_ui_connectable_providers_without_mutating_settings(keep_channels):
    providers = ("slack", "telegram", "discord", "feishu", "dingtalk", "wechat", "wecom", "buzz", "qq")
    base = {
        "channels": {"leader_lease": {"enabled": False, "lease_seconds": 15}},
        "channel_connections": {
            "enabled": True,
            "require_bound_identity": False,
            "notification_locale": "zh-CN",
            **{provider: {"enabled": True} for provider in providers},
        },
    }
    base["channel_connections"]["telegram"]["bot_username"] = "test_bot"
    snapshot = yaml.safe_dump(base)

    config, notes = _overlay(base, keep_channels=keep_channels)

    assert yaml.safe_dump(base) == snapshot
    assert config["channels"]["leader_lease"] == base["channels"]["leader_lease"]
    connections = config["channel_connections"]
    assert connections["enabled"] is True
    assert connections["require_bound_identity"] is False
    assert connections["notification_locale"] == "zh-CN"
    assert connections["telegram"]["bot_username"] == "test_bot"
    assert all(connections[provider]["enabled"] is keep_channels for provider in providers)
    channel_notes = [note for note in notes if "channel_connections" in note]
    if keep_channels:
        assert channel_notes == []
    else:
        assert len(channel_notes) == 1
        assert all(provider in channel_notes[0] for provider in providers)


def test_overlay_drops_a_postgres_checkpointer_pointing_at_the_developers_database():
    # An explicit checkpointer section wins over database.postgres_url for LangGraph
    # checkpoints and the Store, so keeping it would write into the real database.
    base = {"checkpointer": {"type": "postgres", "connection_string": "postgresql://me@db.internal:5432/prod"}}

    config, notes = _overlay(base)

    assert "checkpointer" not in config
    assert any("checkpointer" in note for note in notes)


def test_overlay_points_explicit_sandbox_ownership_at_the_harness_redis():
    base = {
        "sandbox": {
            "use": "deerflow.sandbox.local:LocalSandboxProvider",
            "ownership": {
                "type": "redis",
                "redis_url": "rediss://ops:example-password@prod-redis:6379/0",
                "redis_mode": "cluster",
                "redis_cluster_nodes": ["prod-backup:6379"],
                "renewal_interval_seconds": 7.5,
                "ttl_multiplier": 3,
            },
        }
    }

    config, notes = _overlay(base)

    assert config["sandbox"]["ownership"] == {"type": "redis", "redis_url": REDIS_URL, "renewal_interval_seconds": 7.5, "ttl_multiplier": 3}
    assert any("sandbox.ownership" in note for note in notes)
    assert all("example-password" not in note for note in notes)


def test_overlay_gives_local_aio_sandboxes_a_harness_container_prefix():
    base = {"sandbox": {"use": "deerflow.community.aio_sandbox:AioSandboxProvider", "container_prefix": "deer-flow-sandbox"}}

    config, notes = _overlay(base)

    assert config["sandbox"]["container_prefix"] == SANDBOX_PREFIX
    assert any("container_prefix" in note for note in notes)
    # Omitted prefix (the provider default) is replaced too.
    config, _notes = _overlay({"sandbox": {"use": "deerflow.community.aio_sandbox:AioSandboxProvider"}})
    assert config["sandbox"]["container_prefix"] == SANDBOX_PREFIX


def test_overlay_leaves_provisioner_backed_aio_prefixes_alone():
    base = {"sandbox": {"use": "deerflow.community.aio_sandbox:AioSandboxProvider", "provisioner_url": "http://provisioner:8002"}}

    config, _notes = _overlay(base)

    assert "container_prefix" not in config["sandbox"]


def test_overlay_recognizes_aio_short_id_case_sensitively():
    config, _notes = _overlay({"sandbox": {"use": "aio"}})
    assert config["sandbox"]["container_prefix"] == SANDBOX_PREFIX

    config, _notes = _overlay({"sandbox": {"use": " aio "}})
    assert config["sandbox"]["container_prefix"] == SANDBOX_PREFIX

    config, _notes = _overlay({"sandbox": {"use": "AIO"}})
    assert "container_prefix" not in config["sandbox"]


def test_overlay_leaves_provisioner_backed_aio_short_id_prefix_alone():
    config, _notes = _overlay({"sandbox": {"use": "aio", "provisioner_url": "http://provisioner:8002"}})
    assert "container_prefix" not in config["sandbox"]


def test_sandbox_container_prefix_is_stable_per_state_dir(tmp_path):
    first = mi.sandbox_container_prefix(tmp_path / "a")

    assert first == mi.sandbox_container_prefix(tmp_path / "a")
    assert first != mi.sandbox_container_prefix(tmp_path / "b")
    assert first.startswith("deer-flow-mi-") and first.endswith("-sandbox")
    assert all(ch.isalnum() or ch in "-_." for ch in first)


@pytest.mark.parametrize(
    "memory",
    [
        {"backend_config": {"storage_path": "/srv/real-memory"}},
        {"storage_path": "/srv/real-memory"},  # legacy pre-abstraction spelling, auto-migrated on load
    ],
)
def test_overlay_keeps_deermem_data_inside_the_harness_home(memory):
    config, notes = _overlay({"memory": memory})

    assert "storage_path" not in config["memory"]
    assert "storage_path" not in config["memory"]["backend_config"]
    assert any("storage_path" in note for note in notes)


def test_overlay_keeps_other_data_roots_inside_the_harness():
    base = {
        "blob_storage": {"enabled": True, "backend": "local_fs", "backend_config": {"root": "/mnt/shared/deerflow-blobs"}},
        "database": {"checkpoint_cache": {"type": "redis", "redis_url": "redis://prod-redis:6379/1", "max_entries": 64}},
    }

    config, notes = _overlay(base)

    assert "root" not in config["blob_storage"]["backend_config"]
    assert config["database"]["checkpoint_cache"] == {"type": "redis", "redis_url": REDIS_URL, "max_entries": 64}
    joined = "\n".join(notes)
    assert "blob_storage" in joined and "checkpoint_cache" in joined


def test_overlay_leaves_non_deermem_memory_backends_alone_but_says_so():
    config, notes = _overlay({"memory": {"manager_class": "mem0", "backend_config": {"base_url": "https://mem0.example"}}})

    assert config["memory"]["backend_config"] == {"base_url": "https://mem0.example"}
    assert any("mem0" in note for note in notes)


# ---------------------------------------------------------------------------
# The generated file against the real loader and startup gate
# ---------------------------------------------------------------------------


def _load_generated(tmp_path: Path, monkeypatch, base_path: Path, *, index_dir: Path) -> AppConfig:
    out = tmp_path / "state" / "config.yaml"
    extensions = tmp_path / "extensions_config.json"
    extensions.write_text('{"mcpServers": {}, "skills": {}}', encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(extensions))
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv(mi.RETRIEVAL_INDEX_ENV_VAR, str(index_dir))
    mi.render_config(base_path, out, database_url=DATABASE_URL, redis_url=REDIS_URL, state_dir=tmp_path / "state")
    return AppConfig.from_file(str(out))


def test_generated_config_from_the_example_passes_the_real_startup_gate(tmp_path, monkeypatch, caplog):
    config = _load_generated(tmp_path, monkeypatch, REPO_ROOT / "config.example.yaml", index_dir=tmp_path / "index-a")

    assert multi_instance_declaration(config) is not None
    _enforce_postgres_for_multi_worker(config)  # must not raise SystemExit

    with caplog.at_level(logging.WARNING, logger="app.gateway.deps"):
        _validate_memory_retrieval_index(config)
    assert "retrieval index" not in caplog.text, "each process must keep its index outside the shared storage_path"
    assert config.memory.backend_config["retrieval_index_path"] == str(tmp_path / "index-a")


def test_generated_config_from_a_hostile_base_passes_the_real_startup_gate(tmp_path, monkeypatch):
    base_path = tmp_path / "base.yaml"
    base_path.write_text(
        yaml.safe_dump(
            {
                "config_version": 1,
                "models": [],
                "tools": [{"name": "browser_navigate", "use": "deerflow.community.browser_automation.tools:browser_navigate_tool", "group": "web"}],
                "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider", "ownership": {"type": "memory"}},
                "scheduler": {"enabled": True},
                "database": {"backend": "sqlite", "sqlite_dir": ".deer-flow/data"},
                "run_events": {"backend": "jsonl"},
                "stream_bridge": {"type": "memory"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(MULTI_INSTANCE_ENV_VAR, "1")
    with pytest.raises(SystemExit):
        # Sanity: the base itself is refused under a multi-instance declaration.
        _enforce_postgres_for_multi_worker(AppConfig.from_file(str(base_path)))
    monkeypatch.delenv(MULTI_INSTANCE_ENV_VAR)

    config = _load_generated(tmp_path, monkeypatch, base_path, index_dir=tmp_path / "index-b")

    _enforce_postgres_for_multi_worker(config)


@pytest.mark.parametrize("keep_channels", [False, True])
@pytest.mark.parametrize("yaml_channel_enabled", [False, True])
def test_generated_config_handles_ui_channels_with_disabled_lease(tmp_path, monkeypatch, keep_channels, yaml_channel_enabled):
    base = {
        "config_version": 1,
        "models": [],
        "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
        "channels": {"leader_lease": {"enabled": False}, "telegram": {"enabled": yaml_channel_enabled, "bot_token": "test-token"}},
        "channel_connections": {"enabled": True, "telegram": {"enabled": True, "bot_username": "test_bot"}},
    }
    base_path = tmp_path / "base.yaml"
    base_path.write_text(yaml.safe_dump(base), encoding="utf-8")
    _enforce_postgres_for_multi_worker(AppConfig.from_file(str(base_path)))
    out = tmp_path / "generated.yaml"
    monkeypatch.setenv(mi.RETRIEVAL_INDEX_ENV_VAR, str(tmp_path / "index"))

    mi.render_config(base_path, out, database_url=DATABASE_URL, redis_url=REDIS_URL, state_dir=tmp_path / "state", keep_channels=keep_channels)
    config = AppConfig.from_file(str(out))

    assert config.model_extra["channels"]["leader_lease"] == {"enabled": False}
    if keep_channels:
        assert config.channel_connections.telegram.enabled is True
        with pytest.raises(SystemExit, match="channels.leader_lease.enabled=false while IM channels telegram"):
            _enforce_postgres_for_multi_worker(config)
    else:
        _enforce_postgres_for_multi_worker(config)
        assert config.channel_connections.telegram.enabled is False


def test_each_process_resolves_its_own_retrieval_index(tmp_path, monkeypatch):
    out = tmp_path / "config.yaml"
    mi.render_config(REPO_ROOT / "config.example.yaml", out, database_url=DATABASE_URL, redis_url=REDIS_URL, state_dir=tmp_path)
    raw = yaml.safe_load(out.read_text(encoding="utf-8"))
    resolved = []
    for name in ("a", "b"):
        monkeypatch.setenv(mi.RETRIEVAL_INDEX_ENV_VAR, str(tmp_path / "index" / name))
        resolved.append(AppConfig.resolve_env_variables(raw)["memory"]["backend_config"]["retrieval_index_path"])

    assert resolved[0] != resolved[1]


def test_render_config_writes_a_file_with_a_generated_header(tmp_path):
    out = tmp_path / "nested" / "config.yaml"

    notes = mi.render_config(REPO_ROOT / "config.example.yaml", out, database_url=DATABASE_URL, redis_url=REDIS_URL, state_dir=tmp_path)

    assert isinstance(notes, list)
    text = out.read_text(encoding="utf-8")
    assert text.startswith("# Generated by scripts/dev_multi_instance.sh")
    assert yaml.safe_load(text)["deployment"]["multi_instance"] is True


@pytest.mark.parametrize(("smoke_model", "lease_seconds"), [(False, 180), (True, 30)], ids=["regular", "smoke"])
def test_render_config_bounds_the_heartbeat_only_for_smoke_model(tmp_path, smoke_model, lease_seconds):
    base = tmp_path / "base.yaml"
    base.write_text("run_ownership:\n  lease_seconds: 180\n  grace_seconds: 45\n", encoding="utf-8")
    out = tmp_path / "config.yaml"

    mi.render_config(base, out, database_url=DATABASE_URL, redis_url=REDIS_URL, state_dir=tmp_path, smoke_model=smoke_model)

    assert yaml.safe_load(out.read_text(encoding="utf-8"))["run_ownership"] == {
        "heartbeat_enabled": True,
        "lease_seconds": lease_seconds,
        "grace_seconds": 45,
    }


# ---------------------------------------------------------------------------
# Shared secrets and nginx front
# ---------------------------------------------------------------------------


def test_secrets_file_is_complete_and_stable(tmp_path):
    path = tmp_path / "secrets.env"

    first = mi.ensure_secrets_file(path)
    second = mi.ensure_secrets_file(path)

    assert first == second, "an existing secrets file is reused, never regenerated"
    assert set(first) == set(mi.SHARED_SECRET_NAMES)
    assert all(value for value in first.values())
    assert len(base64.urlsafe_b64decode(first["DEER_FLOW_CREDENTIALS_KEY"])) == 32, "must be a raw Fernet key"
    assert first["AUTH_JWT_SECRET"] != first["DEER_FLOW_INTERNAL_AUTH_TOKEN"]
    # Shell-sourceable KEY=value lines.
    assert sorted(line.split("=", 1)[0] for line in path.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")) == sorted(mi.SHARED_SECRET_NAMES)


@pytest.mark.skipif(os.name == "nt", reason="chmod cannot express owner-only modes on Windows")
@pytest.mark.parametrize("output_kind", ["config", "secrets"])
def test_generated_files_have_owner_only_permissions(tmp_path, output_kind):
    path = tmp_path / ("config.yaml" if output_kind == "config" else "secrets.env")
    if output_kind == "config":
        mi.render_config(REPO_ROOT / "config.example.yaml", path, database_url=DATABASE_URL, redis_url=REDIS_URL, state_dir=tmp_path)
    else:
        mi.ensure_secrets_file(path)

    assert stat.S_IMODE(path.stat().st_mode) == 0o600, "generated files may carry credentials"


def test_nginx_conf_balances_both_gateways(tmp_path):
    text = mi.render_nginx_conf(listen_port=2027, gateway_ports=[8001, 8011], frontend_port=3000, state_dir=tmp_path)

    assert "listen 127.0.0.1:2027;" in text
    assert "server 127.0.0.1:8001;" in text
    assert "server 127.0.0.1:8011;" in text
    assert "X-DeerFlow-Upstream $upstream_addr" in text
    assert f"pid {json.dumps(str(tmp_path / 'run' / 'nginx.pid'), ensure_ascii=False)};" in text


def test_nginx_conf_quotes_paths_with_whitespace(tmp_path):
    state = tmp_path / "mi state"

    text = mi.render_nginx_conf(listen_port=2027, gateway_ports=[8001, 8011], frontend_port=3000, state_dir=state)

    assert f"pid {json.dumps(str(state / 'run' / 'nginx.pid'), ensure_ascii=False)};" in text
    assert f"access_log {json.dumps(str(state / 'logs' / 'nginx-access.log'), ensure_ascii=False)};" in text
    assert f"proxy_temp_path {json.dumps(str(state / 'nginx' / 'temp' / 'proxy'), ensure_ascii=False)};" in text


def test_nginx_conf_rejects_paths_nginx_would_interpolate(tmp_path):
    with pytest.raises(ValueError):
        mi.render_nginx_conf(listen_port=2027, gateway_ports=[8001], frontend_port=3000, state_dir=tmp_path / "$HOME")


@pytest.mark.skipif(shutil.which("nginx") is None, reason="nginx is not installed")
@pytest.mark.parametrize("state_name", ["state", "mi state"])
def test_nginx_conf_is_accepted_by_nginx(tmp_path, state_name):
    state = tmp_path / state_name
    for sub in ("run", "logs", "nginx/temp"):  # the shell creates these before nginx starts
        (state / sub).mkdir(parents=True)
    conf = state / "nginx" / "nginx.conf"
    conf.write_text(mi.render_nginx_conf(listen_port=2027, gateway_ports=[8001, 8011], frontend_port=3000, state_dir=state), encoding="utf-8")

    result = subprocess.run(["nginx", "-t", "-p", str(state / "nginx"), "-c", str(conf)], capture_output=True, text=True, timeout=30)

    assert result.returncode == 0, result.stderr


# ---------------------------------------------------------------------------
# --out validation
# ---------------------------------------------------------------------------

_OUT_ARGV = {
    "render-config": lambda out: ["render-config", "--base", str(REPO_ROOT / "config.example.yaml"), "--out", str(out), "--database-url", DATABASE_URL, "--redis-url", REDIS_URL, "--state-dir", str(out.parent / "state")],
    "secrets": lambda out: ["secrets", "--out", str(out)],
    "nginx-conf": lambda out: ["nginx-conf", "--out", str(out), "--state-dir", str(out.parent / "state"), "--listen-port", "2027", "--gateway-port", "8001", "--gateway-port", "8011"],
}


@pytest.mark.parametrize("command", sorted(_OUT_ARGV))
def test_cli_rejects_a_directory_out_before_writing(tmp_path, capsys, command):
    out = tmp_path / "bundle"
    out.mkdir()

    with pytest.raises(SystemExit) as exit_info:
        mi.main(_OUT_ARGV[command](out))

    assert exit_info.value.code == 2
    assert f"--out must be a file path, not a directory: {out}" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == [out], "a rejected --out must not leave a temporary file behind"


@pytest.mark.parametrize("command", sorted(_OUT_ARGV))
def test_cli_rejects_an_out_whose_parent_is_a_file(tmp_path, capsys, command):
    parent = tmp_path / "not-a-dir"
    parent.write_text("", encoding="utf-8")

    with pytest.raises(SystemExit) as exit_info:
        mi.main(_OUT_ARGV[command](parent / "bundle"))

    assert exit_info.value.code == 2
    assert f"--out parent must be a directory: {parent}" in capsys.readouterr().err


@pytest.mark.parametrize("missing", ["missing", "a/b"])
@pytest.mark.parametrize("command", sorted(_OUT_ARGV))
def test_cli_rejects_a_file_ancestor_behind_missing_directories(tmp_path, capsys, command, missing):
    blocker = tmp_path / "blocker"
    blocker.write_text("", encoding="utf-8")

    with pytest.raises(SystemExit) as exit_info:
        mi.main(_OUT_ARGV[command](blocker / missing / "secrets.env"))

    assert exit_info.value.code == 2
    assert f"--out parent must be a directory: {blocker}" in capsys.readouterr().err


@pytest.mark.parametrize("command", sorted(_OUT_ARGV))
def test_cli_still_creates_missing_out_parents(tmp_path, command):
    out = tmp_path / "a" / "b" / "secrets.env"

    assert mi.main(_OUT_ARGV[command](out)) == 0

    assert out.is_file()


# ---------------------------------------------------------------------------
# Check helpers
# ---------------------------------------------------------------------------


def test_parse_sse_events_keeps_ids_and_event_names():
    lines = [
        ": comment",
        "id: 1-0",
        "event: metadata",
        'data: {"run_id": "r"}',
        "",
        "event: heartbeat",
        "data: {}",
        "",
        "id: 2-0",
        "event: end",
        "data: null",
        "",
    ]

    events = list(mi.parse_sse_events(lines))

    assert [(event.id, event.event) for event in events] == [("1-0", "metadata"), (None, "heartbeat"), ("2-0", "end")]
    assert events[0].data == '{"run_id": "r"}'


def test_check_exit_code_reflects_failures_only():
    assert mi.exit_code([mi.CheckResult("a", mi.PASS, ""), mi.CheckResult("b", mi.SKIP, "")]) == 0
    assert mi.exit_code([mi.CheckResult("a", mi.PASS, ""), mi.CheckResult("b", mi.FAIL, "")]) == 1


def test_check_rejects_the_same_gateway_url_twice(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        mi.main(["check", "--gateway", "A=http://127.0.0.1:8001", "--gateway", "B=http://127.0.0.1:8001/", "--state-dir", str(tmp_path)])
    assert exc.value.code == 2
    assert "distinct Gateway URLs" in capsys.readouterr().err


def test_check_reports_failed_cleanup_without_hiding_the_initial_error(monkeypatch, capsys):
    def check(_):
        error = mi.CheckFailed("cancellation timed out")
        error.add_note("cleanup cancel also failed")
        raise error

    monkeypatch.setattr(mi, "CHECKS", [("cancel", check)])
    results = mi.run_checks(None, out=sys.stdout)
    output = capsys.readouterr().out
    assert mi.exit_code(results) == 1
    assert "cancellation timed out" in output
    assert "cleanup cancel also failed" in output


def _offline_harness(tmp_path, handler, **kwargs):
    import httpx

    h = mi.Harness(gateways=[("A", "http://a.test"), ("B", "http://b.test")], nginx_url=None, state_dir=tmp_path, with_llm=False, timeout=5.0, **kwargs)
    h.http = httpx.Client(transport=httpx.MockTransport(handler))
    return h


def test_sse_resume_never_starts_a_run_when_model_discovery_failed(tmp_path):
    def refuse(request):
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    h = _offline_harness(tmp_path, refuse)
    h.thread_id = "t-1"
    h.models = None  # the internal-token check failed or was skipped

    with pytest.raises(mi.CheckSkipped, match="--with-llm"):
        mi._check_sse_resume(h)


@pytest.mark.parametrize("check", [mi._check_cross_gateway_cancel, mi._check_agent_artifact])
@pytest.mark.parametrize("mode", ["provider", "provider-using-smoke-name", "managed-catalog"])
def test_cross_gateway_checks_never_start_a_provider_model(tmp_path, mode, check):
    def unexpected(request):
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    h = _offline_harness(tmp_path, unexpected)
    h.models = [{"name": "provider-model" if mode == "provider" else mi.SMOKE_MODEL_NAME}]
    use = mi.SMOKE_MODEL_USE if mode == "managed-catalog" else "provider:Model"
    (tmp_path / "config.yaml").write_text(f"models:\n- use: {use}\n", encoding="utf-8")
    if mode == "managed-catalog":
        catalog = tmp_path / "home" / "managed-models" / "catalog.enc"
        catalog.parent.mkdir(parents=True)
        catalog.touch()
    h.with_llm = True
    with pytest.raises(mi.CheckSkipped, match="--smoke-model"):
        check(h)


def test_agent_artifact_local_sandbox_uses_match_catalog():
    assert set(mi.LOCAL_SANDBOX_USES) == set(REGISTERED_LOCAL_USES)


@pytest.fixture
def without_sandbox_catalog(monkeypatch):
    # The standalone script can run before the backend dependencies are installed.
    monkeypatch.setitem(sys.modules, "deerflow.sandbox.catalog", None)


@pytest.mark.parametrize("base", ["sandbox:\n  use: deerflow.community.e2b_sandbox:E2BSandboxProvider", "sandbox:\n  use: deerflow.sandbox.local:OtherProvider", "sandbox:\n  use: [local]", "sandbox: {}", "{}"])
def test_agent_artifact_requires_an_explicit_local_sandbox_before_any_request(tmp_path, base, without_sandbox_catalog):
    def unexpected(request):
        pytest.fail(f"unexpected request {request.method} {request.url}")

    h = _offline_harness(tmp_path, unexpected, models=[{"name": mi.SMOKE_MODEL_NAME}])
    source = tmp_path / "base.yaml"
    source.write_text(base, encoding="utf-8", newline="\n")
    mi.render_config(source, tmp_path / "config.yaml", database_url=DATABASE_URL, redis_url=REDIS_URL, state_dir=tmp_path, smoke_model=True)
    with pytest.raises(mi.CheckSkipped, match="LocalSandboxProvider"):
        mi._check_agent_artifact(h)


@pytest.mark.asyncio
async def test_smoke_model_writes_once_then_presents_only_its_successful_write(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO_ROOT))
    from langchain_core.messages import HumanMessage, ToolMessage
    from scripts.dev_multi_instance_model import SmokeChatModel

    from deerflow.agents.middlewares.tool_result_meta import normalize_tool_message, tool_result_for_model

    model = SmokeChatModel(model=mi.SMOKE_MODEL_NAME, barrier_dir=tmp_path)
    token = "a" * 32
    path, content = mi.smoke_artifact(token)
    assert path.startswith("/mnt/user-data/outputs/") and token in path and token in content
    turn = [HumanMessage(content=mi.ARTIFACT_PROMPT_PREFIX + token)]
    write = await model.ainvoke(turn)
    assert (tmp_path / token).read_text(encoding="ascii")
    (call,) = write.tool_calls
    assert call["name"] == "write_file" and call["args"] == {"path": path, "content": content}
    turn.append(write)

    def feedback(content="OK", status="success", call_id=call["id"]):
        return tool_result_for_model(normalize_tool_message(ToolMessage(content, name="write_file", status=status, tool_call_id=call_id)))

    for failed in (feedback(call_id="unrelated"), feedback(status="error"), feedback("Error: denied"), feedback("not OK")):
        assert not (await model.ainvoke([*turn, failed])).tool_calls
    turn.append(feedback())
    present = await model.ainvoke(turn)
    (delivery,) = present.tool_calls
    assert delivery["id"] != call["id"] and delivery["name"] == "present_files" and delivery["args"] == {"filepaths": [path]}
    for result in ("Successfully presented files", "Error: denied"):
        assert not (await model.ainvoke([*turn, present, ToolMessage(content=result, tool_call_id=delivery["id"])])).tool_calls
    assert (await model.ainvoke([*turn, HumanMessage(content="ping")])).content == "pong"


def _record_smoke_worker(request, barrier_dir, owner_prefix, failure):
    owner = request.url.host == "a.test"
    assert request.method == "POST" and request.url.path == ("/api/threads/t/runs" if owner else "/api/threads/peer/runs")
    payload = json.loads(request.content)
    assert payload["context"] == {"model_name": mi.SMOKE_MODEL_NAME, "model_selection_requested": mi.SMOKE_MODEL_NAME}
    prefix = owner_prefix if owner else mi.IDENTITY_PROMPT_PREFIX
    prompt = payload["input"]["messages"][0]["content"]
    assert prompt.startswith(prefix)
    token = prompt.removeprefix(prefix)
    (barrier_dir / token).write_text("same" if failure == "same-worker" else request.url.host, encoding="ascii")
    return token


@pytest.mark.parametrize(
    ("failure", "sandbox_use"),
    [(None, use) for use in REGISTERED_LOCAL_USES]
    + [(failure, "local") for failure in ("with-llm", "same-worker", "timeout", "error", "delayed", "missing", "null", "non-list", "http-error", "network-error", "duplicate")]
    + [(failure, "local") for failure in ("run_id", "thread_id", "event_type", "stale", "unsatisfied", "extra-path", "mismatch", "missing-file", "extra-byte")],
)
def test_agent_artifact_from_peer_receipt(tmp_path, monkeypatch, failure, sandbox_use, without_sandbox_catalog):
    import httpx

    now = 0.0

    def sleep(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(mi, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    monkeypatch.setattr(mi, "SMOKE_TIMEOUT", 6.0)  # Exercise both sides of the harness's 5s request limit.
    markers = tmp_path / "cancel-barriers"
    markers.mkdir()
    run = "/api/threads/t/runs/r"
    events = f"{run}/events"
    delivery_deadline = None
    reads = []
    token = cancelled = None

    def response(request):
        nonlocal token, cancelled, delivery_deadline
        assert failure != "with-llm"
        host, path = request.url.host, request.url.path
        if path == "/api/threads":
            assert request.method == "POST"
            return httpx.Response(200, json={"thread_id": "t" if host == "a.test" else "peer"})
        if path.endswith("/runs"):
            marker = _record_smoke_worker(request, markers, mi.ARTIFACT_PROMPT_PREFIX, failure)
            if host == "a.test":
                token = marker
            return httpx.Response(200, json={"run_id": "r"})
        if path == f"{run}/cancel":
            assert request.url.params["action"] == "interrupt" and request.extensions["timeout"]["read"] <= 5
            cancelled = (host, request.method)
            return httpx.Response(202)
        assert host == "b.test" and request.method == "GET" and token
        reads.append(path)
        if path == run:
            if failure == "timeout" or len(reads) == 1:
                return httpx.Response(200, json={"status": "running"})
            if failure == "error":
                return httpx.Response(200, json={"status": "error"})
            delivery_deadline = now + mi.SMOKE_TIMEOUT
            return httpx.Response(200, json={"status": "success"})
        output, text = mi.smoke_artifact(token)
        if path == events:
            assert request.url.params == httpx.QueryParams(event_types="run.delivery")
            assert now < delivery_deadline
            assert request.extensions["timeout"]["read"] == pytest.approx(min(h.timeout, delivery_deadline - now))
            if failure == "missing" or (failure == "delayed" and reads.count(events) == 1):
                return httpx.Response(200, json=[])
            if failure == "null":
                return httpx.Response(200, content=b"null")
            if failure == "non-list":
                return httpx.Response(200, json={})
            if failure == "http-error":
                return httpx.Response(503)
            if failure == "network-error":
                raise httpx.ReadError("connection lost", request=request)
            paths = [output + ".old" if failure == "stale" else output]
            presented = [output + ".other"] if failure == "mismatch" else paths * (2 if failure == "extra-path" else 1)
            receipt = {"satisfied": 1 if failure == "unsatisfied" else True, "matched_paths": paths, "by_tool": {"present_files": presented}}
            event = {"thread_id": "t", "run_id": "r", "event_type": "run.delivery", "content": receipt}
            if failure in ("thread_id", "run_id", "event_type"):
                event[failure] = "other"
            return httpx.Response(200, json=[event] * (2 if failure == "duplicate" else 1))
        assert path == f"/api/threads/t/artifacts{output}"
        if failure == "missing-file":
            return httpx.Response(404)
        return httpx.Response(200, content=text.encode() + (b"!" if failure == "extra-byte" else b""))

    h = _offline_harness(tmp_path, response, models=[{"name": mi.SMOKE_MODEL_NAME}])
    (tmp_path / "config.yaml").write_text(f"models:\n- use: {mi.SMOKE_MODEL_USE}\nsandbox:\n  use: {sandbox_use}\n", encoding="utf-8", newline="\n")
    if failure == "with-llm":
        h.with_llm = True
        with pytest.raises(mi.CheckSkipped, match="without --with-llm"):
            mi._check_agent_artifact(h)
        return
    if failure in (None, "delayed"):
        mi._check_agent_artifact(h)
    else:
        messages = {"timeout": "Timed out", "missing": r"Timed out.*run\.delivery", "http-error": "HTTP 503"}
        with pytest.raises(httpx.ReadError if failure == "network-error" else mi.CheckFailed, match=messages.get(failure)):
            mi._check_agent_artifact(h)
    if failure in ("same-worker", "timeout"):
        assert cancelled == ("a.test", "POST")
        assert set(reads) == ({run} if failure == "timeout" else set())
    else:
        expected = [run, run]
        if failure == "missing":
            assert now == pytest.approx(delivery_deadline) and reads.count(events) > 1
            expected.extend([events] * reads.count(events))
        elif failure != "error":
            expected.extend([events, events] if failure == "delayed" else [events])
        if failure in (None, "delayed", "missing-file", "extra-byte"):
            expected.append(f"/api/threads/t/artifacts{mi.smoke_artifact(token)[0]}")
        assert reads == expected and cancelled is None
    assert not list(markers.iterdir())


@pytest.mark.parametrize("failure", [None, "replay-id", "replay-content", "missing-terminal-marker", "same-worker", "keyboard-interrupt"])
def test_cross_gateway_cancel_checks_owner_status_and_peer_replay(tmp_path, monkeypatch, failure):
    import httpx

    calls = []
    barrier_dir = tmp_path / "cancel-barriers"
    barrier_dir.mkdir()
    base_path = "/api/threads/t/runs/r"
    interrupted = False

    def stream_ended(redis_url, run_id, timeout):
        assert interrupted
        assert redis_url == "redis://harness"
        assert run_id == "r"
        assert 0 < timeout <= 5
        return failure != "missing-terminal-marker"

    monkeypatch.setattr(mi, "_stream_ended_in_redis", stream_ended)
    if failure == "missing-terminal-marker":
        monkeypatch.setattr(mi, "SMOKE_TIMEOUT", 0.1)

    def response(request):
        nonlocal interrupted
        host = request.url.host
        path = request.url.path
        calls.append((host, request.method, path))
        if path == "/api/threads":
            return httpx.Response(200, json={"thread_id": "t" if host == "a.test" else "peer"})
        if path in {"/api/threads/t/runs", "/api/threads/peer/runs"}:
            _record_smoke_worker(request, barrier_dir, mi.CANCEL_PROMPT_PREFIX, failure)
            return httpx.Response(200, json={"run_id": "r"})
        if path == base_path:
            return httpx.Response(200, json={"status": "interrupted" if interrupted else "running"})
        if path == f"{base_path}/cancel":
            assert request.url.params["action"] == "interrupt"
            if host == "a.test":
                assert failure is not None
                return httpx.Response(409 if interrupted else 202)
            assert not interrupted
            if failure == "keyboard-interrupt":
                raise KeyboardInterrupt
            interrupted = True
            return httpx.Response(202)
        if path == f"{base_path}/join":
            assert interrupted
            payload = 'id: 2\nevent: values\ndata: {"status":"interrupted"}\n\n'
            terminal = "event: end\ndata: {}\n\n"
            if host == "a.test":
                return httpx.Response(200, text="id: 1\nevent: metadata\ndata: {}\n\n" + payload + terminal)
            assert request.headers["Last-Event-ID"] == "1"
            if failure == "replay-id":
                payload = payload.replace("id: 2", "id: 3")
            if failure == "replay-content":
                payload = payload.replace("event: values", "event: error").replace("interrupted", "failed")
            return httpx.Response(200, text=payload + terminal)
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    h = _offline_harness(tmp_path, response, redis_url="redis://harness")
    h.models = [{"name": mi.SMOKE_MODEL_NAME}]
    (tmp_path / "config.yaml").write_text(f"models:\n- use: {mi.SMOKE_MODEL_USE}\n", encoding="utf-8")
    if failure is None:
        assert "was interrupted from B" in mi._check_cross_gateway_cancel(h)
        assert calls[4:] == [
            ("b.test", "GET", base_path),
            ("b.test", "POST", f"{base_path}/cancel"),
            ("b.test", "GET", base_path),
            ("a.test", "GET", base_path),
            ("a.test", "GET", f"{base_path}/join"),
            ("b.test", "GET", f"{base_path}/join"),
        ]
    else:
        messages = {
            "replay-id": "terminal stream suffix",
            "replay-content": "terminal stream suffix",
            "missing-terminal-marker": "terminal marker in Redis",
            "same-worker": "distinct Gateway processes",
        }
        expected = pytest.raises(KeyboardInterrupt) if failure == "keyboard-interrupt" else pytest.raises(mi.CheckFailed, match=messages[failure])
        with expected:
            mi._check_cross_gateway_cancel(h)
        assert calls[-1] == ("a.test", "POST", f"{base_path}/cancel")
        if failure == "same-worker":
            assert ("b.test", "POST", f"{base_path}/cancel") not in calls
    assert not list(barrier_dir.iterdir())


def test_wait_for_rejects_success_returned_after_deadline(monkeypatch):
    elapsed = [0.0]
    monkeypatch.setattr(mi.time, "monotonic", lambda: elapsed[0])

    def slow_success(remaining):
        elapsed[0] += remaining + 1
        return True

    with pytest.raises(mi.CheckFailed, match="deadline probe"):
        mi._wait_for(slow_success, "deadline probe")


def test_sse_read_enforces_its_budget_while_only_heartbeats_arrive(tmp_path):
    import time as _time

    def heartbeats():
        # A live idle run: comment heartbeats only, for far longer than the budget.
        for _ in range(300):
            _time.sleep(0.01)
            yield b": heartbeat\n\n"

    import httpx

    h = _offline_harness(tmp_path, lambda request: httpx.Response(200, headers={"content-type": "text/event-stream"}, content=heartbeats()))
    started = _time.monotonic()

    with pytest.raises(mi.CheckFailed, match="budget"):
        mi._read_stream(h, "http://a.test", "/api/threads/t/runs/r/join", budget=0.3)

    assert _time.monotonic() - started < 2.0


# ---------------------------------------------------------------------------
# Shell entry point smoke tests (no Docker, no processes)
# ---------------------------------------------------------------------------


def test_shell_script_parses():
    result = subprocess.run([require_script_bash(), "-n", str(SHELL_PATH)], capture_output=True, text=True, timeout=30)

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("flag", ["--help", "help", "-h"])
def test_shell_script_help_lists_every_command_without_side_effects(tmp_path, flag):
    env = {**os.environ, "DEERFLOW_MI_STATE_DIR": str(tmp_path / "state"), "PATH": os.environ.get("PATH", "")}

    result = subprocess.run([require_script_bash(), str(SHELL_PATH), flag], capture_output=True, text=True, timeout=30, env=env)

    assert result.returncode == 0, result.stderr
    for command in ("up", "down", "status", "logs", "check", "restart"):
        assert f"  {command}" in result.stdout
    assert not (tmp_path / "state").exists(), "help must not create harness state"


def test_shell_script_rejects_unknown_commands(tmp_path):
    env = {**os.environ, "DEERFLOW_MI_STATE_DIR": str(tmp_path / "state")}

    result = subprocess.run([require_script_bash(), str(SHELL_PATH), "frobnicate"], capture_output=True, text=True, timeout=30, env=env)

    assert result.returncode != 0
    assert "Unknown command" in result.stderr


_GATEWAY_LOGS = ("gateway-a.log", "gateway-b.log")
_NGINX_LOGS = ("nginx.log", "nginx-error.log", "nginx-access.log")


@pytest.mark.parametrize(
    ("args", "expected"),
    [((), _GATEWAY_LOGS), (("b",), ("gateway-b.log",)), (("nginx",), _NGINX_LOGS), (("all",), _GATEWAY_LOGS + _NGINX_LOGS)],
    ids=["default", "b", "nginx", "all"],
)
def test_shell_script_logs_prints_the_selected_files(tmp_path, args, expected):
    logs = tmp_path / "state" / "logs"
    logs.mkdir(parents=True)
    for name in _GATEWAY_LOGS + _NGINX_LOGS:
        (logs / name).write_text(f"line from {name}\n", encoding="utf-8")
    env = {**os.environ, "DEERFLOW_MI_STATE_DIR": str(tmp_path / "state")}

    result = subprocess.run([require_script_bash(), str(SHELL_PATH), "logs", *args], capture_output=True, text=True, timeout=30, env=env)

    assert result.returncode == 0, result.stderr
    headers = [line.removeprefix("==> ").removesuffix(" <==") for line in result.stdout.splitlines() if line.startswith("==> ")]
    assert [Path(header).name for header in headers] == list(expected)
    for name in expected:
        assert f"line from {name}" in result.stdout


@pytest.mark.parametrize(("args", "expected"), [(("all",), _GATEWAY_LOGS), (("nginx",), ())], ids=["all", "nginx"])
def test_shell_script_logs_skips_nginx_files_when_nginx_never_started(tmp_path, args, expected):
    # start_nginx bails on a missing binary or busy port, leaving only Gateway logs.
    logs = tmp_path / "state" / "logs"
    logs.mkdir(parents=True)
    for name in _GATEWAY_LOGS:
        (logs / name).write_text(f"line from {name}\n", encoding="utf-8")
    env = {**os.environ, "DEERFLOW_MI_STATE_DIR": str(tmp_path / "state")}

    result = subprocess.run([require_script_bash(), str(SHELL_PATH), "logs", *args], capture_output=True, text=True, timeout=30, env=env)

    assert result.returncode == 0, result.stderr
    headers = [line.removeprefix("==> ").removesuffix(" <==") for line in result.stdout.splitlines() if line.startswith("==> ")]
    assert [Path(header).name for header in headers] == list(expected)


def test_makefile_exposes_harness_targets():
    makefile = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")

    for target in ("dev-multi", "dev-multi-check", "dev-multi-down"):
        assert f"\n{target}:" in makefile
        assert f"make {target} " in makefile, f"`make help` should list {target}"


# ---------------------------------------------------------------------------
# Shell lifecycle against stubbed docker / uv / lsof and a fake Gateway
# ---------------------------------------------------------------------------

_DOCKER_STUB = r"""#!/usr/bin/env bash
dir="$(cd "$(dirname "$0")" && pwd)"
state="$dir/containers"
mkdir -p "$state"
{ printf 'docker'; printf ' %s' "$@"; printf '\n'; } >>"$dir/docker.log"
cmd="$1"
shift
case "$cmd" in
    info) exit 0 ;;
    inspect)
        fmt=""
        if [ "$1" = "-f" ]; then fmt="$2"; shift 2; fi
        [ -d "$state/$1" ] || exit 1
        case "$fmt" in
            *state-dir*) cat "$state/$1/deerflow.harness.state-dir" 2>/dev/null; echo ;;
            *deerflow.harness*) cat "$state/$1/deerflow.harness" 2>/dev/null; echo ;;
            *) echo running ;;
        esac
        ;;
    run)
        name=""
        labels=""
        while [ $# -gt 0 ]; do
            case "$1" in
                --name) name="$2"; shift 2 ;;
                --label) labels="$labels$2
"; shift 2 ;;
                -e | -p) shift 2 ;;
                *) shift ;;
            esac
        done
        mkdir -p "$state/$name"
        printf '%s' "$labels" | while IFS= read -r kv; do
            [ -n "$kv" ] && printf '%s' "${kv#*=}" >"$state/$name/${kv%%=*}"
        done
        echo "id-$name"
        ;;
    exec)
        case "$*" in *redis-cli*) echo PONG ;; esac
        ;;
    rm)
        for arg in "$@"; do
            case "$arg" in -*) ;; *) rm -rf "$state/$arg" ;; esac
        done
        ;;
esac
exit 0
"""

_UV_STUB = r"""#!/usr/bin/env bash
dir="$(cd "$(dirname "$0")" && pwd)"
case "$*" in
    *"print(sys.executable)"*) echo "$dir/python" ;;
esac
exit 0
"""

_PYTHON_STUB = r"""#!/usr/bin/env bash
dir="$(cd "$(dirname "$0")" && pwd)"
if [ "${1:-}" = "-m" ] && [ "${2:-}" = "uvicorn" ]; then
    port=""
    previous=""
    for arg in "$@"; do
        [ "$previous" = "--port" ] && port="$arg"
        previous="$arg"
    done
    exec "$REAL_PYTHON" "$dir/fake_gateway.py" app.gateway.app:app "$port"
fi
exec "$REAL_PYTHON" "$@"
"""

_FAKE_GATEWAY = """import sys
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


HTTPServer(("127.0.0.1", int(sys.argv[2])), Handler).serve_forever()
"""

# Ports listed in busy-from-<port> report busy from that call number on; every
# other query falls through to the real lsof (or "free" when it is missing).
_LSOF_STUB = r"""#!/usr/bin/env bash
dir="$(cd "$(dirname "$0")" && pwd)"
port=""
for arg in "$@"; do
    case "$arg" in -iTCP:*) port="${arg#-iTCP:}" ;; esac
done
count=$(( $(cat "$dir/lsof-count-$port" 2>/dev/null || echo 0) + 1 ))
echo "$count" >"$dir/lsof-count-$port"
if [ -f "$dir/busy-from-$port" ] && [ "$count" -ge "$(cat "$dir/busy-from-$port")" ]; then
    echo 99999
    exit 0
fi
[ -n "$REAL_LSOF" ] || exit 1
exec "$REAL_LSOF" "$@"
"""


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def stubbed_harness(tmp_path):
    if os.name == "nt" or shutil.which("bash") is None or shutil.which("curl") is None:
        pytest.skip("POSIX shell lifecycle test")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in (("docker", _DOCKER_STUB), ("uv", _UV_STUB), ("python", _PYTHON_STUB), ("lsof", _LSOF_STUB), ("fake_gateway.py", _FAKE_GATEWAY)):
        path = stubs / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)
    state = tmp_path / "mi state"  # whitespace on purpose
    ports = {"a": _free_port(), "b": _free_port(), "pg": _free_port(), "redis": _free_port()}
    env = {key: value for key, value in os.environ.items() if not key.startswith(("DEERFLOW_MI_", "DEER_FLOW_"))}
    env.update(
        PATH=f"{stubs}{os.pathsep}{os.environ.get('PATH', '')}",
        REAL_PYTHON=sys.executable,
        REAL_LSOF=shutil.which("lsof") or "",
        DEERFLOW_MI_STATE_DIR=str(state),
        DEERFLOW_MI_BASE_CONFIG=str(REPO_ROOT / "config.example.yaml"),
        DEERFLOW_MI_GATEWAY_A_PORT=str(ports["a"]),
        DEERFLOW_MI_GATEWAY_B_PORT=str(ports["b"]),
        DEERFLOW_MI_POSTGRES_PORT=str(ports["pg"]),
        DEERFLOW_MI_REDIS_PORT=str(ports["redis"]),
        DEERFLOW_MI_HEALTH_TIMEOUT="20",
    )

    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(SHELL_PATH), *args], capture_output=True, text=True, timeout=120, env=env)

    yield stubs, state, ports, run

    # Never leak a fake Gateway, whatever the script did.
    for pid_file in (state / "run").glob("*.pid") if (state / "run").is_dir() else []:
        try:
            os.kill(int(pid_file.read_text().strip()), 9)
        except (ValueError, ProcessLookupError):
            pass


def _port_open(port: int) -> bool:
    import socket

    with socket.socket() as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _container(stubs: Path, name: str, *, state_dir: str) -> Path:
    path = stubs / "containers" / name
    path.mkdir(parents=True)
    (path / "deerflow.harness").write_text("dev-multi-instance", encoding="utf-8")
    (path / "deerflow.harness.state-dir").write_text(state_dir, encoding="utf-8")
    return path


def test_up_tears_everything_down_when_b_loses_its_port_after_preflight(stubbed_harness):
    stubs, state, ports, run = stubbed_harness
    (stubs / f"busy-from-{ports['b']}").write_text("2", encoding="utf-8")  # free at preflight, taken when B starts

    result = run("up", "--skip-install", "--no-nginx")

    assert result.returncode != 0
    assert f"Port {ports['b']} is in use" in result.stderr
    assert "Gateway A ready" in result.stdout, "A must have started before B failed"
    assert not _port_open(ports["a"]), "Gateway A must be stopped when up fails"
    assert "Terminated" not in result.stderr, "the Gateway is not a job of the script shell; killing it must not print job notices"
    assert not list((stubs / "containers").iterdir()), "both containers must be removed"
    removals = [line for line in (stubs / "docker.log").read_text().splitlines() if line.startswith("docker rm")]
    assert removals and all(line.startswith("docker rm -f -v ") for line in removals), removals


def test_up_refuses_containers_owned_by_another_state_dir(stubbed_harness):
    stubs, state, _ports, run = stubbed_harness
    foreign = _container(stubs, "deerflow-mi-postgres", state_dir="/elsewhere/.deer-flow/multi-instance")

    result = run("up", "--skip-install", "--no-nginx")

    assert result.returncode != 0
    assert "/elsewhere/.deer-flow/multi-instance" in result.stderr
    assert foreign.is_dir()
    commands = (stubs / "docker.log").read_text()
    assert "docker rm" not in commands and "docker run" not in commands

    down = run("down")

    assert foreign.is_dir(), "down must not remove another harness's container either"
    assert "docker rm" not in (stubs / "docker.log").read_text(), down.stdout + down.stderr


def test_up_replaces_its_own_stale_containers_with_their_volumes(stubbed_harness):
    stubs, state, ports, run = stubbed_harness
    _container(stubs, "deerflow-mi-redis", state_dir=str(state))
    (stubs / f"busy-from-{ports['b']}").write_text("2", encoding="utf-8")  # stop after A so the test stays short

    run("up", "--skip-install", "--no-nginx")

    log = (stubs / "docker.log").read_text().splitlines()
    first_run = next(i for i, line in enumerate(log) if line.startswith("docker run"))
    assert "docker rm -f -v deerflow-mi-redis" in log[:first_run]
    labelled = [line for line in log if line.startswith("docker run")]
    assert all(f"--label deerflow.harness.state-dir={state}" in line for line in labelled), labelled


def test_overlay_leaves_the_channel_leader_lease_block_alone():
    """``channels.leader_lease`` is settings (``enabled: auto``), not a bot to disable."""
    config, notes = _overlay({"channels": {"leader_lease": {"enabled": "auto", "lease_seconds": 15}, "telegram": {"enabled": True}}})

    assert config["channels"]["leader_lease"] == {"enabled": "auto", "lease_seconds": 15}
    assert config["channels"]["telegram"]["enabled"] is False
    joined = "\n".join(notes)
    assert "telegram" in joined
    assert "leader_lease" not in joined
