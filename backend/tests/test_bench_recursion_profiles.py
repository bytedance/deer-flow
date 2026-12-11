"""Offline checks for the benchmark recursion-profile config generator."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.gateway.services import _clamp_recursion_limit, build_run_config, merge_run_context_overrides
from deerflow.config.app_config import AppConfig
from scripts.benchmark.recursion_profiles.profiles import DEFAULT_MAX_RECURSION_LIMIT, PROFILES, build_config, main, parse_args

pytestmark = pytest.mark.benchmark


@pytest.mark.parametrize(("profile", "recursion_limit"), [("gaia", 150), ("swebench-lite", 250), ("long-horizon", 250)])
def test_profile_defaults(profile: str, recursion_limit: int) -> None:
    assert build_config(profile) == {"recursion_limit": recursion_limit}


def test_ceiling_default_tracks_production_config() -> None:
    assert DEFAULT_MAX_RECURSION_LIMIT == AppConfig.model_fields["max_recursion_limit"].default


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_every_profile_survives_the_gateway_clamp_unchanged(profile: str) -> None:
    limit = build_config(profile)["recursion_limit"]
    default = AppConfig.model_fields["recursion_limit"].default
    assert _clamp_recursion_limit(limit, DEFAULT_MAX_RECURSION_LIMIT, default) == limit


def test_configurable_overrides_are_included_only_when_set() -> None:
    config = build_config(
        "swebench-lite",
        recursion_limit=300,
        model_name="k2.6",
        thinking_enabled=True,
        is_plan_mode=True,
        subagent_enabled=True,
    )

    assert config == {
        "recursion_limit": 300,
        "configurable": {"model_name": "k2.6", "thinking_enabled": True, "is_plan_mode": True, "subagent_enabled": True},
    }


def test_cli_emits_json_config(capsys) -> None:
    assert main(["--profile", "swebench-lite", "--model-name", "k2.6", "--thinking-enabled", "--indent", "0"]) == 0
    assert json.loads(capsys.readouterr().out) == {"recursion_limit": 250, "configurable": {"model_name": "k2.6", "thinking_enabled": True}}


@pytest.mark.parametrize(("flag", "key"), [("thinking-enabled", "thinking_enabled"), ("plan-mode", "is_plan_mode"), ("subagent-enabled", "subagent_enabled")])
@pytest.mark.parametrize(("prefix", "expected"), [(None, None), ("--", True), ("--no-", False)])
def test_cli_boolean_overrides(capsys, flag: str, key: str, prefix: str | None, expected: bool | None) -> None:
    args = ["--profile", "gaia"]
    if prefix is not None:
        args.append(f"{prefix}{flag}")
    assert main(args) == 0
    configurable = json.loads(capsys.readouterr().out).get("configurable", {})
    if expected is None:
        assert key not in configurable
    else:
        assert configurable[key] is expected


def test_build_config_preserves_explicit_thinking_false() -> None:
    assert build_config("gaia", thinking_enabled=False)["configurable"]["thinking_enabled"] is False


def test_cli_default_indent_is_pretty_printed(capsys) -> None:
    assert main(["--profile", "gaia"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("{\n")
    assert json.loads(out) == {"recursion_limit": 150}


@pytest.mark.parametrize("flag", ["--recursion-limit", "--max-recursion-limit"])
@pytest.mark.parametrize("value", ["0", "-1", "not-an-int"])
def test_limits_must_be_positive_integers(flag: str, value: str) -> None:
    with pytest.raises(SystemExit):
        parse_args(["--profile", "gaia", flag, value])


@pytest.mark.parametrize("value", ["", " \t"])
def test_cli_rejects_blank_model_name(capsys, value: str) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--profile", "gaia", "--model-name", value])

    assert excinfo.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "argument --model-name: must not be blank" in output.err


@pytest.mark.parametrize("value", [0, -5, True, "250"])
def test_build_config_rejects_values_the_gateway_would_replace(value: object) -> None:
    with pytest.raises(ValueError, match="must be a positive integer"):
        build_config("gaia", recursion_limit=value)  # type: ignore[arg-type]


@pytest.mark.parametrize("ceiling", [0, -1, True, float("nan"), "1000"])
def test_build_config_rejects_a_ceiling_that_is_not_a_positive_int(ceiling: object) -> None:
    with pytest.raises(ValueError, match="max_recursion_limit must be a positive integer"):
        build_config("gaia", recursion_limit=5000, max_recursion_limit=ceiling)  # type: ignore[arg-type]


def test_override_above_server_ceiling_is_rejected() -> None:
    with pytest.raises(ValueError, match="exceeds max_recursion_limit"):
        build_config("gaia", recursion_limit=DEFAULT_MAX_RECURSION_LIMIT + 1)


def test_override_equal_to_server_ceiling_is_allowed() -> None:
    assert build_config("gaia", recursion_limit=DEFAULT_MAX_RECURSION_LIMIT) == {"recursion_limit": DEFAULT_MAX_RECURSION_LIMIT}


def test_custom_server_ceiling_allows_higher_override() -> None:
    assert build_config("gaia", recursion_limit=1500, max_recursion_limit=2000) == {"recursion_limit": 1500}


def test_cli_forwards_custom_server_ceiling(capsys) -> None:
    assert main(["--profile", "gaia", "--recursion-limit", "1500", "--max-recursion-limit", "2000", "--indent", "0"]) == 0
    assert json.loads(capsys.readouterr().out) == {"recursion_limit": 1500}


def test_profile_default_above_custom_server_ceiling_is_rejected() -> None:
    with pytest.raises(ValueError, match="exceeds max_recursion_limit"):
        build_config("gaia", max_recursion_limit=100)


def test_cli_rejects_override_above_server_ceiling(capsys) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--profile", "gaia", "--recursion-limit", "1500"])
    assert excinfo.value.code == 2
    assert "exceeds max_recursion_limit" in capsys.readouterr().err


def test_cli_model_selection_note_is_on_stderr(capsys) -> None:
    assert main(["--profile", "swebench-lite", "--model-name", "k2.6"]) == 0
    output = capsys.readouterr()
    assert json.loads(output.out) == build_config("swebench-lite", model_name="k2.6")
    assert "README.md#pin-the-model" in output.err
    assert "backend/scripts/benchmark/recursion_profiles/README.md" in output.err
    assert len(output.err.splitlines()) == 1

    assert main(["--profile", "swebench-lite"]) == 0
    output = capsys.readouterr()
    assert json.loads(output.out) == build_config("swebench-lite")
    assert output.err == ""


def test_documented_model_selection_reaches_runtime_context() -> None:
    readme = (Path(__file__).resolve().parents[1] / "scripts/benchmark/recursion_profiles/README.md").read_text(encoding="utf-8")
    section = readme.split("## Pin the model\n", 1)[1].split("\n## ", 1)[0]
    body = json.loads(section.split("```json\n", 1)[1].split("\n```", 1)[0])
    assert set(body) == {"config", "context"}
    assert body["config"] == build_config("swebench-lite", model_name="k2.6")

    app_config = AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}})
    config = build_run_config("thread-1", body["config"], None, app_config=app_config)
    merge_run_context_overrides(config, body["context"])
    assert config["context"]["model_name"] == "k2.6"
    assert config["context"]["model_selection_requested"] == "k2.6"
    assert config["configurable"]["model_name"] == "k2.6"


def test_mismatched_documented_model_selection_is_rejected() -> None:
    body = {"config": build_config("swebench-lite", model_name="k2.6"), "context": {"model_name": "k2.6", "model_selection_requested": "other"}}
    app_config = AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}})
    config = build_run_config("thread-1", body["config"], None, app_config=app_config)
    with pytest.raises(HTTPException) as excinfo:
        merge_run_context_overrides(config, body["context"])
    assert excinfo.value.status_code == 400
