"""Core behavior tests for MCP client server config building."""

import logging

import pytest

from deerflow.config.extensions_config import ExtensionsConfig, McpServerConfig
from deerflow.mcp.client import build_server_params, build_servers_config


def test_build_server_params_stdio_success():
    config = McpServerConfig(
        type="stdio",
        command="npx",
        args=["-y", "my-mcp-server"],
        env={"API_KEY": "secret"},
    )

    params = build_server_params("my-server", config)

    assert params == {
        "transport": "stdio",
        "command": "npx",
        "args": ["-y", "my-mcp-server"],
        "env": {"API_KEY": "secret"},
    }


@pytest.mark.parametrize("cwd", [None, ""], ids=["null", "empty"])
def test_build_server_params_omits_empty_stdio_cwd(cwd: str | None):
    config = McpServerConfig(command="python", args=["server.py"], cwd=cwd)

    assert build_server_params("local", config) == {
        "transport": "stdio",
        "command": "python",
        "args": ["server.py"],
    }


def test_extensions_config_resolves_env_variables_inside_nested_collections(monkeypatch):
    monkeypatch.setenv("MCP_TOKEN", "secret")
    monkeypatch.delenv("MISSING_TOKEN", raising=False)
    raw_config = {
        "args": ["--token", "$MCP_TOKEN", {"nested": ["$MCP_TOKEN", "$MISSING_TOKEN"]}],
        "tuple_args": ("$MCP_TOKEN", "$MISSING_TOKEN"),
        "env": {"API_KEY": "$MCP_TOKEN"},
        "enabled": True,
        "timeout": 30,
    }

    resolved = ExtensionsConfig.resolve_env_variables(raw_config)

    assert resolved["args"] == ["--token", "secret", {"nested": ["secret", ""]}]
    assert resolved["tuple_args"] == ("secret", "")
    assert resolved["env"] == {"API_KEY": "secret"}
    assert resolved["enabled"] is True
    assert resolved["timeout"] == 30


def test_build_server_params_stdio_requires_command():
    config = McpServerConfig(type="stdio", command=None)

    with pytest.raises(ValueError, match="requires 'command' field"):
        build_server_params("broken-stdio", config)


@pytest.mark.parametrize("transport", ["sse", "http"])
def test_build_server_params_http_like_success(transport: str):
    config = McpServerConfig(
        type=transport,
        url="https://example.com/mcp",
        headers={"Authorization": "Bearer token"},
    )

    params = build_server_params("remote-server", config)

    assert params == {
        "transport": transport,
        "url": "https://example.com/mcp",
        "headers": {"Authorization": "Bearer token"},
    }


@pytest.mark.parametrize("transport", ["sse", "http"])
def test_build_server_params_does_not_forward_stdio_cwd_to_remote_transports(transport: str):
    config = McpServerConfig(type=transport, url="https://example.com/mcp", cwd="/local/server")

    assert build_server_params("remote-server", config) == {
        "transport": transport,
        "url": "https://example.com/mcp",
    }


@pytest.mark.parametrize("transport", ["sse", "http"])
def test_build_server_params_http_like_requires_url(transport: str):
    config = McpServerConfig(type=transport, url=None)

    with pytest.raises(ValueError, match="requires 'url' field"):
        build_server_params("broken-remote", config)


def test_build_server_params_rejects_unsupported_transport():
    config = McpServerConfig(type="websocket")

    with pytest.raises(ValueError, match="unsupported transport type"):
        build_server_params("bad-transport", config)


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("Bearer static-secret-123\n", "line break"),
        ("Bearer static-secret-caf\u00e9", "outside ASCII"),
        ("Bearer static-secret-456 ", "whitespace"),
    ],
    ids=["trailing-newline", "non-ascii", "trailing-space"],
)
def test_build_server_params_rejects_illegal_header_value(value: str, reason: str):
    """A statically configured value the transport would refuse is denied here.

    h11 renders the full value into its exception message on a line break or
    surrounding whitespace, which ToolErrorHandlingMiddleware turns into a
    model-visible ToolMessage. These values are API keys often enough that the
    denial names the header and the reason instead.
    """
    config = McpServerConfig(type="http", url="https://example.com/mcp", headers={"Authorization": value})

    with pytest.raises(ValueError) as excinfo:
        build_server_params("remote-server", config)

    message = str(excinfo.value)
    assert reason in message
    assert "static-secret" not in message
    assert "Authorization" in message


def test_build_servers_config_drops_only_the_server_with_an_illegal_header(caplog):
    config = ExtensionsConfig.model_validate(
        {
            "mcpServers": {
                "broken": {
                    "enabled": True,
                    "type": "http",
                    "url": "https://example.com/mcp",
                    "headers": {"Authorization": "Bearer static-secret-123\n"},
                },
                "healthy": {
                    "enabled": True,
                    "type": "http",
                    "url": "https://example.com/mcp",
                    "headers": {"Authorization": "Bearer fine"},
                },
            }
        }
    )

    with caplog.at_level(logging.ERROR, logger="deerflow.mcp.client"):
        servers_config = build_servers_config(config)

    # One bad server does not take the others down with it, and the log that
    # explains the drop does not carry the value either.
    assert set(servers_config) == {"healthy"}
    assert "static-secret" not in caplog.text


@pytest.mark.parametrize("transport", ["sse", "http"])
def test_mcp_server_config_accepts_transport_alias(transport: str):
    """The MCP-spec ``transport`` field should be accepted as an alias for ``type``.

    Regression test for https://github.com/bytedance/deer-flow/issues/3238 — a
    remote MCP server configured with only ``transport: sse`` was previously
    misidentified as ``stdio`` (the default for ``type``).
    """
    config = McpServerConfig.model_validate(
        {
            "transport": transport,
            "url": "https://example.com/mcp",
        }
    )

    assert config.type == transport

    params = build_server_params("aliased-server", config)
    assert params["transport"] == transport
    assert params["url"] == "https://example.com/mcp"


def test_mcp_server_config_type_takes_precedence_over_transport():
    """When both ``type`` and ``transport`` are provided, ``type`` wins."""
    config = McpServerConfig.model_validate(
        {
            "type": "http",
            "transport": "sse",
            "url": "https://example.com/mcp",
        }
    )

    assert config.type == "http"


@pytest.mark.parametrize("field", ["type", "transport"])
@pytest.mark.parametrize(
    ("spelling", "canonical"),
    [
        ("streamable_http", "http"),
        ("streamable-http", "http"),
        ("streamableHttp", "http"),
        ("HTTP", "http"),
        (" sse ", "sse"),
        ("SSE", "sse"),
    ],
)
def test_mcp_server_config_canonicalizes_remote_transport_spellings(field: str, spelling: str, canonical: str):
    """Spellings the Gateway and the frontend parser accept must reach a runnable transport.

    ``streamable_http`` is the name many MCP server READMEs use, and the
    frontend parser accepts it. Before canonicalization the runtime rejected it
    as an unsupported transport, and build_servers_config silently dropped the
    server.
    """
    config = McpServerConfig.model_validate({field: spelling, "url": "https://example.com/mcp", "headers": {"Authorization": "Bearer token"}})

    assert config.type == canonical

    params = build_server_params("remote", config)
    assert params["transport"] == canonical
    assert params["url"] == "https://example.com/mcp"
    assert params["headers"] == {"Authorization": "Bearer token"}


@pytest.mark.parametrize("blank_type", ["", "   ", "\t\n"])
def test_mcp_server_config_blank_type_falls_back_to_transport_consistently(blank_type: str):
    """A whitespace-only ``type`` must not shadow ``transport``.

    Routing has to be the same on the first parse and after the config has been
    dumped and read back.
    """
    raw = {"type": blank_type, "transport": "http", "url": "https://example.org/mcp"}

    first = McpServerConfig.model_validate(raw)
    round_tripped = McpServerConfig.model_validate(first.model_dump())

    assert first.type == "http"
    assert round_tripped.type == first.type
    assert build_server_params("remote", first) == build_server_params("remote", round_tripped)


@pytest.mark.parametrize(
    ("transport_fields", "expected"),
    [
        # Whitespace-only fields name no transport: canonical stdio default.
        ({"type": "   "}, "stdio"),
        ({"transport": "   "}, "stdio"),
        ({"type": "\t", "transport": " "}, "stdio"),
        ({"type": None, "transport": "   "}, "stdio"),
        ({"type": "   ", "transport": 1}, "stdio"),
        # Recognized literals are canonicalized; ``type`` wins unless blank.
        ({"type": " STDIO "}, "stdio"),
        ({"type": "sse", "transport": "http"}, "sse"),
        ({"type": "   ", "transport": "Streamable-HTTP"}, "http"),
        ({"type": "", "transport": " SSE "}, "sse"),
        # Anything else keeps its exact spelling.
        ({"type": "$EXAMPLE_MCP_TRANSPORT", "transport": "http"}, "$EXAMPLE_MCP_TRANSPORT"),
        ({"type": "", "transport": "$EXAMPLE_MCP_TRANSPORT"}, "$EXAMPLE_MCP_TRANSPORT"),
        ({"type": " WebSocket "}, " WebSocket "),
    ],
)
def test_mcp_server_config_resolves_transport_and_survives_round_trip(transport_fields: dict, expected: str):
    first = McpServerConfig.model_validate({**transport_fields, "command": "npx", "url": "https://example.com/mcp"})
    round_tripped = McpServerConfig.model_validate(first.model_dump())

    assert first.type == expected
    assert round_tripped.type == expected


@pytest.mark.parametrize("transport_fields", [{"type": "   "}, {"transport": "   "}])
def test_mcp_server_config_whitespace_default_selects_stdio_user_credential_mode(transport_fields: dict):
    """The whitespace default must behave like an explicit ``stdio`` server.

    ``uses_user_scoped_stdio_auth`` decides whether discovery injects the
    per-user credential, so it has to agree with the connection that is built.
    """
    server = {"command": "npx", "user_auth": {"env_var": "API_TOKEN", "users": {"u1": "secret"}}}

    explicit = McpServerConfig.model_validate({**server, "type": "stdio"})
    defaulted = McpServerConfig.model_validate({**server, **transport_fields})

    assert explicit.uses_user_scoped_stdio_auth is True
    assert defaulted.uses_user_scoped_stdio_auth is True
    assert defaulted.type == explicit.type
    assert build_server_params("local", defaulted) == build_server_params("local", explicit)


@pytest.mark.parametrize("field", ["type", "transport"])
@pytest.mark.parametrize("value", ["$EXAMPLE_MCP_TRANSPORT", " $Example_Mcp_Transport ", "WebSocket"])
def test_mcp_server_config_preserves_unrecognized_transport_values(field: str, value: str):
    """Only recognized transport literals are rewritten.

    An unresolved ``$ENV_VAR`` placeholder has to keep its exact spelling so it
    still resolves after the Gateway writes the config back.
    """
    config = McpServerConfig.model_validate({field: value, "url": "https://example.com/mcp"})

    assert config.type == value


def test_build_servers_config_keeps_streamable_http_server():
    extensions = ExtensionsConfig(
        mcp_servers={
            "remote": McpServerConfig.model_validate({"type": "streamable_http", "url": "https://example.com/mcp"}),
        }
    )

    result = build_servers_config(extensions)

    assert result["remote"]["transport"] == "http"


def test_build_servers_config_returns_empty_when_no_enabled_servers():
    extensions = ExtensionsConfig(
        mcp_servers={
            "disabled-a": McpServerConfig(enabled=False, type="stdio", command="echo"),
            "disabled-b": McpServerConfig(enabled=False, type="http", url="https://example.com"),
        },
        skills={},
    )

    assert build_servers_config(extensions) == {}


def test_build_servers_config_skips_invalid_server_and_keeps_valid_ones():
    extensions = ExtensionsConfig(
        mcp_servers={
            "valid-stdio": McpServerConfig(enabled=True, type="stdio", command="npx", args=["server"]),
            "invalid-stdio": McpServerConfig(enabled=True, type="stdio", command=None),
            "disabled-http": McpServerConfig(enabled=False, type="http", url="https://disabled.example.com"),
        },
        skills={},
    )

    result = build_servers_config(extensions)

    assert "valid-stdio" in result
    assert result["valid-stdio"]["transport"] == "stdio"
    assert "invalid-stdio" not in result
    assert "disabled-http" not in result


def test_build_server_params_excludes_tool_call_timeout():
    """tool_call_timeout must NOT appear in the connection dict.

    langchain-mcp-adapters passes the connection dict to create_session(),
    which forwards unknown keys to _create_stdio_session(), causing TypeError.
    The timeout is read from McpServerConfig at the tool wrapper call-site
    instead.  Regression for PR #3843 P1 bug.
    """
    config = McpServerConfig(
        type="stdio",
        command="npx",
        args=["-y", "my-mcp-server"],
        tool_call_timeout=30.0,
    )

    params = build_server_params("my-server", config)

    assert "tool_call_timeout" not in params
    assert params == {
        "transport": "stdio",
        "command": "npx",
        "args": ["-y", "my-mcp-server"],
    }


def test_parallel_search_example_is_explicitly_opt_in_and_uses_anonymous_http_transport():
    """The shipped example must not enable or authenticate the optional free server."""
    import json
    from pathlib import Path

    example = json.loads((Path(__file__).parents[2] / "extensions_config.example.json").read_text())
    parallel = example["mcpServers"]["parallel-search"]

    assert parallel["enabled"] is False
    assert parallel["type"] == "http"
    assert parallel["url"] == "https://search.parallel.ai/mcp"
    assert parallel["headers"] == {"User-Agent": "deer-flow"}

    config = ExtensionsConfig.model_validate(example)
    assert "parallel-search" not in build_servers_config(config)

    config.mcp_servers["parallel-search"].enabled = True
    assert build_servers_config(config)["parallel-search"] == {
        "transport": "http",
        "url": "https://search.parallel.ai/mcp",
        "headers": {"User-Agent": "deer-flow"},
    }


def test_fxmacrodata_example_is_explicitly_opt_in_and_uses_anonymous_http_transport():
    """The optional FXMacroData entry ships disabled and without credentials."""
    import json
    from pathlib import Path

    example = json.loads((Path(__file__).parents[2] / "extensions_config.example.json").read_text(encoding="utf-8"))
    fxmacrodata = example["mcpServers"]["fxmacrodata"]

    assert fxmacrodata["enabled"] is False
    assert fxmacrodata["type"] == "http"
    assert fxmacrodata["url"] == "https://mcp.fxmacrodata.com/mcp"
    assert fxmacrodata["headers"] == {"User-Agent": "deer-flow"}

    config = ExtensionsConfig.model_validate(example)
    assert "fxmacrodata" not in build_servers_config(config)

    config.mcp_servers["fxmacrodata"].enabled = True
    assert build_servers_config(config)["fxmacrodata"] == {
        "transport": "http",
        "url": "https://mcp.fxmacrodata.com/mcp",
        "headers": {"User-Agent": "deer-flow"},
    }
