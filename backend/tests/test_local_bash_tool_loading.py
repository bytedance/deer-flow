from types import SimpleNamespace

from deerflow.sandbox.security import is_host_bash_allowed, uses_local_sandbox_provider
from deerflow.tools.tools import get_available_tools


def _make_config(*, allow_host_bash: bool, sandbox_use: str = "deerflow.sandbox.local:LocalSandboxProvider", extra_tools: list[SimpleNamespace] | None = None):
    return SimpleNamespace(
        tools=[
            SimpleNamespace(name="bash", group="bash", use="deerflow.sandbox.tools:bash_tool"),
            SimpleNamespace(name="ls", group="file:read", use="tests:ls_tool"),
            *(extra_tools or []),
        ],
        models=[],
        sandbox=SimpleNamespace(
            use=sandbox_use,
            allow_host_bash=allow_host_bash,
        ),
        tool_search=SimpleNamespace(enabled=False),
        get_model_config=lambda name: None,
    )


def test_get_available_tools_hides_bash_for_default_local_sandbox(monkeypatch):
    monkeypatch.setattr("deerflow.tools.tools.get_app_config", lambda: _make_config(allow_host_bash=False))
    monkeypatch.setattr(
        "deerflow.tools.tools.resolve_variable",
        lambda use, _: SimpleNamespace(name="bash" if "bash" in use else "ls"),
    )

    names = [tool.name for tool in get_available_tools(include_mcp=False, subagent_enabled=False)]

    assert "bash" not in names
    assert "ls" in names


def test_get_available_tools_hides_bash_with_legacy_local_setting(monkeypatch):
    monkeypatch.setattr("deerflow.tools.tools.get_app_config", lambda: _make_config(allow_host_bash=True))
    monkeypatch.setattr(
        "deerflow.tools.tools.resolve_variable",
        lambda use, _: SimpleNamespace(name="bash" if "bash" in use else "ls"),
    )

    names = [tool.name for tool in get_available_tools(include_mcp=False, subagent_enabled=False)]

    assert "bash" not in names
    assert "ls" in names


def test_get_available_tools_hides_renamed_host_bash_alias(monkeypatch):
    config = _make_config(
        allow_host_bash=False,
        extra_tools=[SimpleNamespace(name="shell", group="bash", use="deerflow.sandbox.tools:bash_tool")],
    )
    monkeypatch.setattr("deerflow.tools.tools.get_app_config", lambda: config)
    monkeypatch.setattr(
        "deerflow.tools.tools.resolve_variable",
        lambda use, _: SimpleNamespace(name="bash" if "bash_tool" in use else "ls"),
    )

    names = [tool.name for tool in get_available_tools(include_mcp=False, subagent_enabled=False)]

    assert "bash" not in names
    assert "shell" not in names
    assert "ls" in names


def test_get_available_tools_keeps_bash_for_aio_sandbox(monkeypatch):
    config = _make_config(
        allow_host_bash=False,
        sandbox_use="deerflow.community.aio_sandbox:AioSandboxProvider",
    )
    monkeypatch.setattr("deerflow.tools.tools.get_app_config", lambda: config)
    monkeypatch.setattr(
        "deerflow.tools.tools.resolve_variable",
        lambda use, _: SimpleNamespace(name="bash" if "bash_tool" in use else "ls"),
    )

    names = [tool.name for tool in get_available_tools(include_mcp=False, subagent_enabled=False)]

    assert "bash" in names
    assert "ls" in names


def test_is_host_bash_allowed_defaults_false_when_sandbox_missing():
    assert is_host_bash_allowed(SimpleNamespace()) is False
    assert is_host_bash_allowed(SimpleNamespace(sandbox=None)) is False


def test_is_host_bash_allowed_blocks_local_short_id_aliases_blank_and_unknown():
    for blocked_use in (
        "local",
        "  local  ",
        "deerflow.sandbox.local:LocalSandboxProvider",
        "deerflow.sandbox.local.local_sandbox_provider:LocalSandboxProvider",
        "deerflow.sandbox.local.__init__:LocalSandboxProvider",
        "",
        "   ",
        "typo",
        "Local",
        ":",
        "local:",
    ):
        assert is_host_bash_allowed(SimpleNamespace(sandbox=SimpleNamespace(use=blocked_use))) is False


def test_is_host_bash_allowed_allows_isolated_short_ids():
    for isolated_use in ("aio", "vefaas", "opensandbox", "e2b", "boxlite", "boxd", "tenki"):
        assert is_host_bash_allowed(SimpleNamespace(sandbox=SimpleNamespace(use=isolated_use))) is True


def test_get_available_tools_hides_bash_for_local_short_id(monkeypatch):
    config = _make_config(allow_host_bash=True, sandbox_use="local")
    monkeypatch.setattr("deerflow.tools.tools.get_app_config", lambda: config)
    monkeypatch.setattr(
        "deerflow.tools.tools.resolve_variable",
        lambda use, _: SimpleNamespace(name="bash" if "bash_tool" in use else "ls"),
    )

    names = [tool.name for tool in get_available_tools(include_mcp=False, subagent_enabled=False)]

    assert "bash" not in names
    assert "ls" in names


def test_get_available_tools_keeps_bash_for_aio_short_id(monkeypatch):
    config = _make_config(allow_host_bash=False, sandbox_use="aio")
    monkeypatch.setattr("deerflow.tools.tools.get_app_config", lambda: config)
    monkeypatch.setattr(
        "deerflow.tools.tools.resolve_variable",
        lambda use, _: SimpleNamespace(name="bash" if "bash_tool" in use else "ls"),
    )

    names = [tool.name for tool in get_available_tools(include_mcp=False, subagent_enabled=False)]

    assert "bash" in names
    assert "ls" in names


def test_security_helpers_support_mapping_sandbox_configs():
    local_cfg = SimpleNamespace(sandbox={"use": "local"})
    aio_cfg = SimpleNamespace(sandbox={"use": "deerflow.community.aio_sandbox:AioSandboxProvider"})
    blank_cfg = SimpleNamespace(sandbox={"use": ""})

    assert uses_local_sandbox_provider(local_cfg) is True
    assert is_host_bash_allowed(local_cfg) is False
    assert uses_local_sandbox_provider(aio_cfg) is False
    assert is_host_bash_allowed(aio_cfg) is True
    assert uses_local_sandbox_provider(blank_cfg) is False
    assert is_host_bash_allowed(blank_cfg) is False
