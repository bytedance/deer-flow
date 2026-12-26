"""Unit tests for the SDK-free sandbox provider catalog and capability resolver."""

from __future__ import annotations

import builtins
import importlib
import logging
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from deerflow.sandbox import (
    SandboxCapabilities,
    SandboxProvider,
    SandboxProviderDescriptor,
    catalog,
    get_builtin_sandbox_descriptors,
    resolve_sandbox_capabilities,
    resolve_sandbox_descriptor,
    resolve_sandbox_factory_path,
)
from deerflow.sandbox import sandbox_provider as sandbox_provider_module

_EXPECTED_BUILTINS = {
    "local": (
        "deerflow.sandbox.local:LocalSandboxProvider",
        ("deerflow.sandbox.local.local_sandbox_provider:LocalSandboxProvider",),
    ),
    "aio": (
        "deerflow.community.aio_sandbox:AioSandboxProvider",
        ("deerflow.community.aio_sandbox.aio_sandbox_provider:AioSandboxProvider",),
    ),
    "vefaas": (
        "deerflow.community.vefaas_sandbox:VeFaaSSandboxProvider",
        ("deerflow.community.vefaas_sandbox.provider:VeFaaSSandboxProvider",),
    ),
    "opensandbox": (
        "deerflow.community.opensandbox:OpenSandboxProvider",
        ("deerflow.community.opensandbox.provider:OpenSandboxProvider",),
    ),
    "e2b": (
        "deerflow.community.e2b_sandbox:E2BSandboxProvider",
        ("deerflow.community.e2b_sandbox.e2b_sandbox_provider:E2BSandboxProvider",),
    ),
    "boxlite": (
        "deerflow.community.boxlite:BoxliteProvider",
        ("deerflow.community.boxlite.provider:BoxliteProvider",),
    ),
    "boxd": (
        "deerflow.community.boxd_sandbox:BoxdSandboxProvider",
        ("deerflow.community.boxd_sandbox.boxd_sandbox_provider:BoxdSandboxProvider",),
    ),
    "tenki": (
        "deerflow.community.tenki:TenkiSandboxProvider",
        ("deerflow.community.tenki.provider:TenkiSandboxProvider",),
    ),
    "bwrap": (
        "deerflow.sandbox.bwrap:BwrapSandboxProvider",
        ("deerflow.sandbox.bwrap.bwrap_sandbox_provider:BwrapSandboxProvider",),
    ),
}


def _make_stub_provider_cls(name: str, module_name: str, supports_isolated_bash: bool | None):
    def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
        return "ext-1"

    def get(self, sandbox_id: str):
        return None

    def release(self, sandbox_id: str) -> None:
        pass

    return type(
        name,
        (SandboxProvider,),
        {
            "__module__": module_name,
            "supports_isolated_bash": supports_isolated_bash,
            "acquire": acquire,
            "get": get,
            "release": release,
        },
    )


def test_catalog_import_and_lookups_are_strictly_sdk_free():
    """Importing catalog and resolving built-in and unregistered paths imports no provider or SDK."""
    harness_root = Path(__file__).resolve().parent.parent / "packages" / "harness"
    script = """
import sys
from types import SimpleNamespace
import deerflow.sandbox
from deerflow.sandbox import (
    get_builtin_sandbox_descriptors,
    resolve_sandbox_capabilities,
    resolve_sandbox_descriptor,
    resolve_sandbox_factory_path,
)

for desc in get_builtin_sandbox_descriptors():
    for key in (desc.id, desc.factory, *desc.class_path_aliases):
        assert resolve_sandbox_descriptor(key) is desc
        assert resolve_sandbox_factory_path(key) == desc.factory
        resolve_sandbox_capabilities(SimpleNamespace(use=key))
        resolve_sandbox_capabilities(SimpleNamespace(use=key, provisioner_url="http://provisioner:8002"))

before_unregistered = set(sys.modules)
local_init_caps = resolve_sandbox_capabilities(SimpleNamespace(use="deerflow.sandbox.local.__init__:LocalSandboxProvider"))
assert local_init_caps.supports_isolated_bash is False, "cold local namespace spelling must fail closed"
caps = resolve_sandbox_capabilities(SimpleNamespace(use="acme.unloaded_provider:ExternalSandboxProvider"))
assert caps.supports_isolated_bash is True
assert caps.supports_prewarm is False
assert caps.lark_cli_runtime_mode == "none"

from types import ModuleType
from deerflow.sandbox import SandboxProvider

class _LoadedStub(SandboxProvider):
    supports_isolated_bash = False
    def acquire(self, thread_id=None, *, user_id=None): return "id"
    def get(self, sandbox_id): return None
    def release(self, sandbox_id): pass

fake_mod = ModuleType("_sdk_free_loaded_stub")
fake_mod.LoadedStub = _LoadedStub
sys.modules["_sdk_free_loaded_stub"] = fake_mod
loaded_caps = resolve_sandbox_capabilities(SimpleNamespace(use="_sdk_free_loaded_stub:LoadedStub"))
assert loaded_caps.supports_isolated_bash is False
del sys.modules["_sdk_free_loaded_stub"]

newly_loaded = sorted(set(sys.modules) - before_unregistered)
assert not newly_loaded, f"Unregistered lookup unexpectedly loaded modules: {newly_loaded}"

banned_prefixes = (
    "deerflow.community",
    "deerflow.sandbox.local",
    "e2b",
    "e2b_code_interpreter",
    "boxlite",
    "boxd",
    "tenki",
    "opensandbox",
    "kubernetes",
    "docker",
)
imported = [
    name for name in sorted(sys.modules)
    if any(name == prefix or name.startswith(prefix + ".") for prefix in banned_prefixes)
]
assert not imported, f"Unexpected provider/SDK imports: {imported}"
"""
    env = os.environ.copy()
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{harness_root}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else str(harness_root)
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 0, f"SDK-free check failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"


def test_builtin_descriptors_match_all_nine_providers():
    assert SandboxProvider.supports_isolated_bash is None
    descriptors = get_builtin_sandbox_descriptors()
    assert len(descriptors) == 9
    assert all(isinstance(desc, SandboxProviderDescriptor) for desc in descriptors)
    assert {desc.id for desc in descriptors} == set(_EXPECTED_BUILTINS)

    for desc in descriptors:
        expected_factory, expected_aliases = _EXPECTED_BUILTINS[desc.id]
        assert desc.factory == expected_factory
        assert desc.class_path_aliases == expected_aliases
        if desc.id == "aio":
            assert desc.validate_config == "deerflow.community.aio_sandbox.remote_backend:validate_aio_sandbox_config"
        elif desc.id == "bwrap":
            assert desc.validate_config == "deerflow.sandbox.bwrap.bwrap_sandbox_provider:validate_bwrap_sandbox_config"
        else:
            assert desc.validate_config is None
        assert desc.probe_readiness is None
        if desc.id == "bwrap":
            assert desc.accepted_option_keys == frozenset({"share_network", "cgroup"})
        else:
            assert desc.accepted_option_keys == frozenset()
        assert desc.legacy_option_mappings == {}
        assert hash(desc) == hash(resolve_sandbox_descriptor(desc.factory))
        assert {desc: desc.id}[desc] == desc.id
        assert resolve_sandbox_descriptor(desc.id) is desc
        assert resolve_sandbox_descriptor(f"  {desc.id}  ") is desc
        assert resolve_sandbox_descriptor(desc.factory) is desc
        for alias in desc.class_path_aliases:
            assert resolve_sandbox_descriptor(alias) is desc
    assert len(set(descriptors)) == 9


def test_build_descriptor_lookup_rejects_duplicate_keys():
    first = SandboxProviderDescriptor(
        id="dup",
        display_name="First",
        factory="pkg.a:FirstProvider",
        resolve_capabilities=lambda _cfg: SandboxCapabilities(True, False, "none"),
    )
    second = SandboxProviderDescriptor(
        id="dup",
        display_name="Second",
        factory="pkg.b:SecondProvider",
        resolve_capabilities=lambda _cfg: SandboxCapabilities(True, False, "none"),
    )
    with pytest.raises(RuntimeError, match="Duplicate sandbox catalog key"):
        catalog._build_descriptor_lookup((first, second))


@pytest.mark.parametrize(
    "raw_use",
    [
        "",
        "   ",
        "does-not-exist",
        "Local",
        "AIO",
        "acme.sandbox:CustomProvider",
        None,
        123,
    ],
)
def test_resolve_sandbox_descriptor_returns_none_for_unmatched_inputs(raw_use):
    assert resolve_sandbox_descriptor(raw_use) is None


def test_resolve_sandbox_factory_path_resolves_short_ids_aliases_and_custom_paths():
    for short_id, (factory, aliases) in _EXPECTED_BUILTINS.items():
        assert resolve_sandbox_factory_path(short_id) == factory
        assert resolve_sandbox_factory_path(f"  {short_id}  ") == factory
        assert resolve_sandbox_factory_path(factory) == factory
        for alias in aliases:
            assert resolve_sandbox_factory_path(alias) == factory

    assert resolve_sandbox_factory_path("  acme.sandbox:CustomProvider  ") == "acme.sandbox:CustomProvider"
    assert resolve_sandbox_factory_path("acme.sandbox.__init__:CustomProvider") == "acme.sandbox:CustomProvider"
    assert resolve_sandbox_descriptor("deerflow.community.aio_sandbox.__init__:AioSandboxProvider") is resolve_sandbox_descriptor("aio")
    assert resolve_sandbox_factory_path("deerflow.community.aio_sandbox.__init__:AioSandboxProvider") == "deerflow.community.aio_sandbox:AioSandboxProvider"


@pytest.mark.parametrize(
    ("invalid_use", "expected_pattern"),
    [
        ("", "must not be blank"),
        ("   ", "must not be blank"),
        ("does-not-exist", "Unknown sandbox provider"),
        ("Local", "Unknown sandbox provider"),
        (":", "Invalid sandbox provider class path"),
        ("local:", "Invalid sandbox provider class path"),
        (":LocalSandboxProvider", "Invalid sandbox provider class path"),
        ("a:b:c", "Invalid sandbox provider class path"),
        ("foo bar:Baz", "Invalid sandbox provider class path"),
        (".relative.mod:Provider", "Invalid sandbox provider class path"),
        ("acme..mod:Provider", "Invalid sandbox provider class path"),
        (None, "Invalid sandbox provider"),
        (42, "Invalid sandbox provider"),
    ],
)
def test_resolve_sandbox_factory_path_rejects_unknown_and_malformed_inputs(invalid_use, expected_pattern):
    with pytest.raises(ValueError, match=expected_pattern):
        resolve_sandbox_factory_path(invalid_use)


@pytest.mark.parametrize(
    ("sandbox_config", "expected"),
    [
        (
            SimpleNamespace(use="local"),
            SandboxCapabilities(supports_isolated_bash=False, supports_prewarm=False, lark_cli_runtime_mode="none"),
        ),
        (
            SimpleNamespace(use="deerflow.sandbox.local:LocalSandboxProvider"),
            SandboxCapabilities(supports_isolated_bash=False, supports_prewarm=False, lark_cli_runtime_mode="none"),
        ),
        (
            SimpleNamespace(use="deerflow.sandbox.local.local_sandbox_provider:LocalSandboxProvider"),
            SandboxCapabilities(supports_isolated_bash=False, supports_prewarm=False, lark_cli_runtime_mode="none"),
        ),
        (
            SimpleNamespace(use="aio"),
            SandboxCapabilities(supports_isolated_bash=True, supports_prewarm=True, lark_cli_runtime_mode="local_mount"),
        ),
        (
            SimpleNamespace(use="aio", provisioner_url=""),
            SandboxCapabilities(supports_isolated_bash=True, supports_prewarm=True, lark_cli_runtime_mode="local_mount"),
        ),
        (
            SimpleNamespace(use="aio", provisioner_url="   "),
            SandboxCapabilities(supports_isolated_bash=True, supports_prewarm=True, lark_cli_runtime_mode="remote_probe"),
        ),
        (
            SimpleNamespace(use="aio", provisioner_url="http://provisioner:8002"),
            SandboxCapabilities(supports_isolated_bash=True, supports_prewarm=True, lark_cli_runtime_mode="remote_probe"),
        ),
        (
            {"use": "deerflow.community.aio_sandbox:AioSandboxProvider", "provisioner_url": "http://provisioner:8002"},
            SandboxCapabilities(supports_isolated_bash=True, supports_prewarm=True, lark_cli_runtime_mode="remote_probe"),
        ),
        (
            SimpleNamespace(use="vefaas"),
            SandboxCapabilities(supports_isolated_bash=True, supports_prewarm=True, lark_cli_runtime_mode="none"),
        ),
        (
            SimpleNamespace(use="opensandbox"),
            SandboxCapabilities(supports_isolated_bash=True, supports_prewarm=False, lark_cli_runtime_mode="none"),
        ),
        (
            SimpleNamespace(use="e2b"),
            SandboxCapabilities(supports_isolated_bash=True, supports_prewarm=False, lark_cli_runtime_mode="none"),
        ),
        (
            SimpleNamespace(use="boxlite"),
            SandboxCapabilities(supports_isolated_bash=True, supports_prewarm=False, lark_cli_runtime_mode="none"),
        ),
        (
            SimpleNamespace(use="boxd"),
            SandboxCapabilities(supports_isolated_bash=True, supports_prewarm=False, lark_cli_runtime_mode="none"),
        ),
        (
            SimpleNamespace(use="tenki"),
            SandboxCapabilities(supports_isolated_bash=True, supports_prewarm=False, lark_cli_runtime_mode="none"),
        ),
    ],
)
def test_resolve_sandbox_capabilities_for_builtin_providers(sandbox_config, expected):
    assert resolve_sandbox_capabilities(sandbox_config) == expected


@pytest.mark.parametrize(
    "sandbox_config",
    [
        None,
        SimpleNamespace(),
        SimpleNamespace(use=None),
        SimpleNamespace(use=""),
        SimpleNamespace(use="   "),
        SimpleNamespace(use="typo"),
        SimpleNamespace(use="Local"),
        SimpleNamespace(use=":"),
        SimpleNamespace(use="local:"),
        SimpleNamespace(use=":LocalSandboxProvider"),
        SimpleNamespace(use="a:b:c"),
    ],
)
def test_resolve_sandbox_capabilities_fails_closed_for_blank_unknown_or_malformed_use(sandbox_config):
    caps = resolve_sandbox_capabilities(sandbox_config)
    assert caps == SandboxCapabilities(
        supports_isolated_bash=False,
        supports_prewarm=False,
        lark_cli_runtime_mode="none",
    )


def test_unregistered_custom_provider_warns_once_without_importing(monkeypatch, caplog):
    sandbox_provider_module.reset_sandbox_provider()
    monkeypatch.setattr(catalog, "_UNREGISTERED_PROVIDER_WARNED", set())

    real_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name.startswith("acme"):
            pytest.fail(f"resolve_sandbox_capabilities must not import {name!r}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda *_args, **_kwargs: pytest.fail("resolve_sandbox_capabilities must not call importlib.import_module"),
    )

    custom_use = "acme.unloaded_provider:ExternalSandboxProvider"
    with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.catalog"):
        first = resolve_sandbox_capabilities(SimpleNamespace(use=custom_use))
        second = resolve_sandbox_capabilities(SimpleNamespace(use=custom_use))

    expected = SandboxCapabilities(
        supports_isolated_bash=True,
        supports_prewarm=False,
        lark_cli_runtime_mode="none",
    )
    assert first == expected
    assert second == expected
    warnings = [record for record in caplog.records if custom_use in record.getMessage()]
    assert len(warnings) == 1


@pytest.mark.parametrize(
    ("cls_module", "configured_use", "declared", "expected_bash", "expects_warning"),
    [
        # Exact module match honors both False and True without warning.
        ("acme.custom.provider", "acme.custom.provider:ExternalHostProvider", False, False, False),
        ("acme.custom.provider", "acme.custom.provider:ExternalHostProvider", True, True, False),
        # Unloaded package-prefix fallback is conservative: honors False (fail-closed)
        # but never borrows True without verifying the exported symbol in sys.modules.
        ("acme.custom.provider", "acme.custom:ExternalHostProvider", False, False, False),
        ("acme.custom.provider", "acme.custom:ExternalHostProvider", True, True, True),
    ],
)
def test_unregistered_custom_provider_respects_matching_initialized_provider_declaration(
    monkeypatch,
    caplog,
    cls_module,
    configured_use,
    declared,
    expected_bash,
    expects_warning,
):
    provider_cls = _make_stub_provider_cls("ExternalHostProvider", cls_module, declared)
    sandbox_provider_module.reset_sandbox_provider()
    monkeypatch.setattr(catalog, "_UNREGISTERED_PROVIDER_WARNED", set())
    sandbox_provider_module.set_sandbox_provider(provider_cls())
    try:
        with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.catalog"):
            caps = resolve_sandbox_capabilities(SimpleNamespace(use=configured_use))
        assert caps == SandboxCapabilities(
            supports_isolated_bash=expected_bash,
            supports_prewarm=False,
            lark_cli_runtime_mode="none",
        )
        assert bool(caplog.records) is expects_warning
    finally:
        sandbox_provider_module.reset_sandbox_provider()


def test_unloaded_prefix_fallback_still_fails_closed_for_local_subclass(monkeypatch, caplog):
    """A False declaration inherited from LocalSandboxProvider fails closed on an unloaded package prefix."""
    from deerflow.sandbox.local import LocalSandboxProvider

    class _CustomLocalHostProvider(LocalSandboxProvider):
        pass

    _CustomLocalHostProvider.__module__ = "acme.local_host.impl"
    sandbox_provider_module.reset_sandbox_provider()
    monkeypatch.setattr(catalog, "_UNREGISTERED_PROVIDER_WARNED", set())
    monkeypatch.delitem(sys.modules, "acme.local_host", raising=False)
    sandbox_provider_module.set_sandbox_provider(_CustomLocalHostProvider())
    try:
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.catalog"):
            caps = resolve_sandbox_capabilities(SimpleNamespace(use="acme.local_host:_CustomLocalHostProvider"))
        assert caps == SandboxCapabilities(
            supports_isolated_bash=False,
            supports_prewarm=False,
            lark_cli_runtime_mode="none",
        )
        assert not caplog.records
    finally:
        sandbox_provider_module.reset_sandbox_provider()


@pytest.mark.parametrize("singleton_declared", [False, True])
def test_unregistered_custom_provider_does_not_borrow_mismatched_initialized_provider(
    monkeypatch,
    caplog,
    singleton_declared,
):
    """An initialized provider for class A must never lend its declaration to class B."""
    singleton_cls = _make_stub_provider_cls("ProviderA", "acme.alpha.provider", singleton_declared)
    sandbox_provider_module.reset_sandbox_provider()
    monkeypatch.setattr(catalog, "_UNREGISTERED_PROVIDER_WARNED", set())
    sandbox_provider_module.set_sandbox_provider(singleton_cls())
    try:
        other_use = "acme.beta:ProviderB"
        with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.catalog"):
            caps = resolve_sandbox_capabilities(SimpleNamespace(use=other_use))
        assert caps == SandboxCapabilities(
            supports_isolated_bash=True,
            supports_prewarm=False,
            lark_cli_runtime_mode="none",
        )
        assert any(other_use in record.getMessage() for record in caplog.records)
    finally:
        sandbox_provider_module.reset_sandbox_provider()


@pytest.mark.parametrize("declared", [False, True])
def test_unregistered_custom_provider_respects_already_loaded_class_declaration(monkeypatch, caplog, declared):
    module_name = "_deerflow_test_loaded_custom_sandbox_provider"
    provider_cls = _make_stub_provider_cls("LoadedCustomProvider", module_name, declared)
    fake_module = ModuleType(module_name)
    fake_module.LoadedCustomProvider = provider_cls
    monkeypatch.setitem(sys.modules, module_name, fake_module)
    monkeypatch.setattr(catalog, "_UNREGISTERED_PROVIDER_WARNED", set())
    sandbox_provider_module.reset_sandbox_provider()

    with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.catalog"):
        caps = resolve_sandbox_capabilities(SimpleNamespace(use=f"{module_name}:LoadedCustomProvider"))

    assert caps == SandboxCapabilities(
        supports_isolated_bash=declared,
        supports_prewarm=False,
        lark_cli_runtime_mode="none",
    )
    assert not caplog.records


@pytest.mark.parametrize(
    ("exported_declared", "sibling_declared", "expected_bash", "expects_warning"),
    [
        (False, True, False, False),
        (True, False, True, False),
        (None, False, True, True),
    ],
)
def test_same_named_sibling_class_does_not_borrow_declaration(
    monkeypatch,
    caplog,
    exported_declared,
    sibling_declared,
    expected_bash,
    expects_warning,
):
    """When ``acme.pkg`` is loaded, ``acme.pkg:Worker`` must not borrow from ``acme.pkg.impl:Worker``."""
    pkg_name = "_deerflow_test_sibling_pkg"
    exported_cls = _make_stub_provider_cls("Worker", f"{pkg_name}.public", exported_declared)
    sibling_cls = _make_stub_provider_cls("Worker", f"{pkg_name}.impl", sibling_declared)
    fake_pkg = ModuleType(pkg_name)
    fake_pkg.Worker = exported_cls
    monkeypatch.setitem(sys.modules, pkg_name, fake_pkg)
    monkeypatch.setattr(catalog, "_UNREGISTERED_PROVIDER_WARNED", set())
    sandbox_provider_module.reset_sandbox_provider()
    sandbox_provider_module.set_sandbox_provider(sibling_cls())
    try:
        with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.catalog"):
            caps = resolve_sandbox_capabilities(SimpleNamespace(use=f"{pkg_name}:Worker"))
        assert caps == SandboxCapabilities(
            supports_isolated_bash=expected_bash,
            supports_prewarm=False,
            lark_cli_runtime_mode="none",
        )
        assert bool(caplog.records) is expects_warning
    finally:
        sandbox_provider_module.reset_sandbox_provider()


def test_reexported_and_subclassed_local_sandbox_provider_fail_closed(monkeypatch, caplog):
    """External re-exports and subclasses of LocalSandboxProvider must fail closed."""
    from deerflow.sandbox.local import LocalSandboxProvider

    class _CustomLocalProvider(LocalSandboxProvider):
        pass

    module_name = "_deerflow_test_local_reexport"
    fake_module = ModuleType(module_name)
    fake_module.HostFiles = LocalSandboxProvider
    fake_module.CustomLocalProvider = _CustomLocalProvider
    monkeypatch.setitem(sys.modules, module_name, fake_module)
    monkeypatch.setattr(catalog, "_UNREGISTERED_PROVIDER_WARNED", set())
    sandbox_provider_module.reset_sandbox_provider()

    with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.catalog"):
        reexport_caps = resolve_sandbox_capabilities(SimpleNamespace(use=f"{module_name}:HostFiles"))
        subclass_caps = resolve_sandbox_capabilities(SimpleNamespace(use=f"{module_name}:CustomLocalProvider"))

    expected = SandboxCapabilities(
        supports_isolated_bash=False,
        supports_prewarm=False,
        lark_cli_runtime_mode="none",
    )
    assert reexport_caps == expected
    assert subclass_caps == expected
    assert not caplog.records


@pytest.mark.parametrize(
    "exported_obj",
    [
        SimpleNamespace(supports_isolated_bash=False),
        type("NotAProvider", (), {"supports_isolated_bash": False}),
        _make_stub_provider_cls("IntDeclaredProvider", "_deerflow_test_non_provider_attr", 0),
        _make_stub_provider_cls("StrDeclaredProvider", "_deerflow_test_non_provider_attr", "false"),
    ],
)
def test_non_provider_and_non_bool_declarations_are_ignored(monkeypatch, caplog, exported_obj):
    """Non-SandboxProvider objects and non-bool attribute values must not be treated as declarations."""
    module_name = "_deerflow_test_non_provider_attr"
    fake_module = ModuleType(module_name)
    fake_module.Target = exported_obj
    monkeypatch.setitem(sys.modules, module_name, fake_module)
    monkeypatch.setattr(catalog, "_UNREGISTERED_PROVIDER_WARNED", set())
    sandbox_provider_module.reset_sandbox_provider()

    use_path = f"{module_name}:Target"
    with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.catalog"):
        caps = resolve_sandbox_capabilities(SimpleNamespace(use=use_path))

    assert caps == SandboxCapabilities(
        supports_isolated_bash=True,
        supports_prewarm=False,
        lark_cli_runtime_mode="none",
    )
    assert any(use_path in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize(
    "local_spelling",
    [
        "deerflow.sandbox.local.__init__:LocalSandboxProvider",
        "deerflow.sandbox.local:SomeOtherName",
        "deerflow.sandbox.local.local_sandbox:LocalSandbox",
    ],
)
@pytest.mark.parametrize("warm", [False, True])
def test_local_namespace_spellings_fail_closed_cold_and_warm(monkeypatch, caplog, local_spelling, warm):
    """Unregistered spellings inside ``deerflow.sandbox.local`` fail closed with or without the module loaded."""
    from deerflow.config.sandbox_config import is_local_sandbox_use

    sandbox_provider_module.reset_sandbox_provider()
    monkeypatch.setattr(catalog, "_UNREGISTERED_PROVIDER_WARNED", set())
    module_path = local_spelling.partition(":")[0]
    if warm:
        importlib.import_module(module_path)
    else:
        # Synthetic cold state simulating first tool assembly before the module is imported.
        monkeypatch.delitem(sys.modules, module_path, raising=False)

    with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.catalog"):
        caps = resolve_sandbox_capabilities(SimpleNamespace(use=local_spelling))

    assert caps == SandboxCapabilities(
        supports_isolated_bash=False,
        supports_prewarm=False,
        lark_cli_runtime_mode="none",
    )
    assert is_local_sandbox_use(local_spelling) is True
    assert not caplog.records


def test_unloaded_external_local_reexport_warns_until_module_loaded(monkeypatch, caplog):
    """Unloaded external re-exports of LocalSandboxProvider keep transitional True+warning until loaded."""
    from deerflow.sandbox.local import LocalSandboxProvider

    module_name = "_deerflow_test_unloaded_local_reexport"
    use_path = f"{module_name}:HostFiles"
    sandbox_provider_module.reset_sandbox_provider()
    monkeypatch.setattr(catalog, "_UNREGISTERED_PROVIDER_WARNED", set())
    monkeypatch.delitem(sys.modules, module_name, raising=False)
    sandbox_provider_module.set_sandbox_provider(LocalSandboxProvider())
    try:
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.catalog"):
            cold_caps = resolve_sandbox_capabilities(SimpleNamespace(use=use_path))
        assert cold_caps == SandboxCapabilities(
            supports_isolated_bash=True,
            supports_prewarm=False,
            lark_cli_runtime_mode="none",
        )
        warnings = [record for record in caplog.records if use_path in record.getMessage()]
        assert len(warnings) == 1

        fake_module = ModuleType(module_name)
        fake_module.HostFiles = LocalSandboxProvider
        monkeypatch.setitem(sys.modules, module_name, fake_module)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.catalog"):
            warm_caps = resolve_sandbox_capabilities(SimpleNamespace(use=use_path))
        assert warm_caps == SandboxCapabilities(
            supports_isolated_bash=False,
            supports_prewarm=False,
            lark_cli_runtime_mode="none",
        )
        assert not caplog.records
    finally:
        sandbox_provider_module.reset_sandbox_provider()


def test_pep562_lazy_module_getattr_is_never_invoked(monkeypatch, caplog):
    """PEP 562 ``__getattr__`` hooks on loaded modules must never execute during capability lookup."""
    called: list[str] = []
    module_name = "_deerflow_test_pep562_module"
    lazy_module = ModuleType(module_name)

    def _module_getattr(name: str):
        called.append(name)
        raise ImportError(f"optional SDK not installed for {name}")

    lazy_module.__getattr__ = _module_getattr  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, module_name, lazy_module)
    monkeypatch.setattr(catalog, "_UNREGISTERED_PROVIDER_WARNED", set())
    sandbox_provider_module.reset_sandbox_provider()

    use_path = f"{module_name}:LazyProvider"
    with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.catalog"):
        caps = resolve_sandbox_capabilities(SimpleNamespace(use=use_path))

    assert not called
    assert caps == SandboxCapabilities(
        supports_isolated_bash=True,
        supports_prewarm=False,
        lark_cli_runtime_mode="none",
    )
    assert any(use_path in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize(
    ("singleton_module", "singleton_name", "singleton_declared", "expected_bash", "expects_warning"),
    [
        ("_deerflow_test_partial_mod", "PartialProvider", False, False, False),
        ("_deerflow_test_partial_mod", "PartialProvider", True, True, False),
        ("_deerflow_test_partial_mod.impl", "PartialProvider", False, False, False),
        ("_deerflow_test_partial_mod.impl", "PartialProvider", True, True, True),
        ("_deerflow_test_other_mod", "OtherProvider", False, True, True),
    ],
)
def test_loaded_module_missing_attribute_falls_through_to_matching_singleton(
    monkeypatch,
    caplog,
    singleton_module,
    singleton_name,
    singleton_declared,
    expected_bash,
    expects_warning,
):
    """A loaded module missing ``attr_name`` in ``__dict__`` falls through to the singleton checks."""
    module_name = "_deerflow_test_partial_mod"
    partial_module = ModuleType(module_name)
    monkeypatch.setitem(sys.modules, module_name, partial_module)
    monkeypatch.setattr(catalog, "_UNREGISTERED_PROVIDER_WARNED", set())

    singleton_cls = _make_stub_provider_cls(singleton_name, singleton_module, singleton_declared)
    sandbox_provider_module.reset_sandbox_provider()
    sandbox_provider_module.set_sandbox_provider(singleton_cls())
    try:
        with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.catalog"):
            caps = resolve_sandbox_capabilities(SimpleNamespace(use=f"{module_name}:PartialProvider"))
        assert caps == SandboxCapabilities(
            supports_isolated_bash=expected_bash,
            supports_prewarm=False,
            lark_cli_runtime_mode="none",
        )
        assert bool(caplog.records) is expects_warning
    finally:
        sandbox_provider_module.reset_sandbox_provider()


@pytest.mark.parametrize(
    "non_local_use",
    [
        "deerflow.sandbox.local_other:Provider",
        "deerflow.sandbox.localize:Provider",
        "my.deerflow.sandbox.local:LocalSandboxProvider",
    ],
)
def test_local_namespace_guard_does_not_match_sibling_prefixes(monkeypatch, non_local_use):
    """Sibling module prefixes containing ``local`` are not treated as the built-in local namespace."""
    from deerflow.config.sandbox_config import is_local_sandbox_use

    module_path = non_local_use.partition(":")[0]
    assert catalog.is_local_namespace_module(module_path) is False
    assert is_local_sandbox_use(non_local_use) is False

    sandbox_provider_module.reset_sandbox_provider()
    monkeypatch.setattr(catalog, "_UNREGISTERED_PROVIDER_WARNED", set())
    caps = resolve_sandbox_capabilities(SimpleNamespace(use=non_local_use))
    assert caps.supports_isolated_bash is True


@pytest.mark.parametrize(
    ("singleton_module", "singleton_name", "singleton_declared", "expected_bash", "expects_warning"),
    [
        ("_deerflow_test_shadowed_mod", "ShadowedProvider", False, False, False),
        ("_deerflow_test_shadowed_mod", "ShadowedProvider", True, True, False),
        ("_deerflow_test_other_mod", "OtherProvider", False, True, True),
    ],
)
def test_shadowed_non_provider_attribute_falls_through_to_matching_singleton(
    monkeypatch,
    caplog,
    singleton_module,
    singleton_name,
    singleton_declared,
    expected_bash,
    expects_warning,
):
    """When ``attr_name`` in ``__dict__`` is not a SandboxProvider subclass, fall through to singleton checks."""
    module_name = "_deerflow_test_shadowed_mod"
    shadowed_module = ModuleType(module_name)
    shadowed_module.ShadowedProvider = lambda: None  # factory function shadowing the class name
    monkeypatch.setitem(sys.modules, module_name, shadowed_module)
    monkeypatch.setattr(catalog, "_UNREGISTERED_PROVIDER_WARNED", set())

    singleton_cls = _make_stub_provider_cls(singleton_name, singleton_module, singleton_declared)
    sandbox_provider_module.reset_sandbox_provider()
    sandbox_provider_module.set_sandbox_provider(singleton_cls())
    try:
        with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.catalog"):
            caps = resolve_sandbox_capabilities(SimpleNamespace(use=f"{module_name}:ShadowedProvider"))
        assert caps == SandboxCapabilities(
            supports_isolated_bash=expected_bash,
            supports_prewarm=False,
            lark_cli_runtime_mode="none",
        )
        assert bool(caplog.records) is expects_warning
    finally:
        sandbox_provider_module.reset_sandbox_provider()


def test_raising_property_and_metaclass_getattr_are_not_invoked(monkeypatch, caplog):
    """``inspect.getattr_static`` must never invoke raising descriptors or metaclass ``__getattr__``."""
    from abc import ABCMeta

    class _RaisingMeta(ABCMeta):
        def __getattr__(cls, name: str):
            raise RuntimeError(f"metaclass __getattr__ must not be called for {name}")

    class _RaisingPropertyProvider(SandboxProvider, metaclass=_RaisingMeta):
        @property
        def supports_isolated_bash(self) -> bool:
            raise RuntimeError("instance property must not be evaluated during static lookup")

        def acquire(self, thread_id: str | None = None, *, user_id: str | None = None) -> str:
            return "id"

        def get(self, sandbox_id: str):
            return None

        def release(self, sandbox_id: str) -> None:
            pass

    module_name = "_deerflow_test_raising_descriptor_mod"
    _RaisingPropertyProvider.__module__ = module_name
    fake_module = ModuleType(module_name)
    fake_module.RaisingPropertyProvider = _RaisingPropertyProvider
    monkeypatch.setitem(sys.modules, module_name, fake_module)
    monkeypatch.setattr(catalog, "_UNREGISTERED_PROVIDER_WARNED", set())
    sandbox_provider_module.reset_sandbox_provider()
    sandbox_provider_module.set_sandbox_provider(_RaisingPropertyProvider())
    try:
        use_path = f"{module_name}:RaisingPropertyProvider"
        with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.catalog"):
            caps = resolve_sandbox_capabilities(SimpleNamespace(use=use_path))
        assert caps == SandboxCapabilities(
            supports_isolated_bash=True,
            supports_prewarm=False,
            lark_cli_runtime_mode="none",
        )
        assert any(use_path in record.getMessage() for record in caplog.records)
    finally:
        sandbox_provider_module.reset_sandbox_provider()


def test_loaded_provider_class_with_non_bool_declaration_and_matching_singleton_warns(monkeypatch, caplog):
    """A loaded SandboxProvider with a non-bool declaration and matching singleton falls back to transitional warning."""
    module_name = "_deerflow_test_non_bool_matching_singleton"
    provider_cls = _make_stub_provider_cls("NonBoolProvider", module_name, "false")
    fake_module = ModuleType(module_name)
    fake_module.NonBoolProvider = provider_cls
    monkeypatch.setitem(sys.modules, module_name, fake_module)
    monkeypatch.setattr(catalog, "_UNREGISTERED_PROVIDER_WARNED", set())
    sandbox_provider_module.reset_sandbox_provider()
    sandbox_provider_module.set_sandbox_provider(provider_cls())
    try:
        use_path = f"{module_name}:NonBoolProvider"
        with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.catalog"):
            caps = resolve_sandbox_capabilities(SimpleNamespace(use=use_path))
        assert caps == SandboxCapabilities(
            supports_isolated_bash=True,
            supports_prewarm=False,
            lark_cli_runtime_mode="none",
        )
        assert any(use_path in record.getMessage() for record in caplog.records)
    finally:
        sandbox_provider_module.reset_sandbox_provider()


def test_lazy_loader_module_is_never_executed_during_capability_lookup(monkeypatch, caplog):
    """``importlib.util.LazyLoader`` modules in ``sys.modules`` must stay unexecuted on capability lookup."""
    import importlib.abc
    import importlib.util

    exec_calls: list[str] = []
    module_name = "_deerflow_test_lazy_loader_provider_mod"

    class _RecordingLoader(importlib.abc.Loader):
        def create_module(self, spec):
            return None

        def exec_module(self, module):
            exec_calls.append(module.__name__)
            module.LazyProvider = _make_stub_provider_cls("LazyProvider", module.__name__, False)

    spec = importlib.util.spec_from_loader(module_name, importlib.util.LazyLoader(_RecordingLoader()))
    assert spec is not None
    lazy_module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(lazy_module)

    monkeypatch.setitem(sys.modules, module_name, lazy_module)
    monkeypatch.setattr(catalog, "_UNREGISTERED_PROVIDER_WARNED", set())
    sandbox_provider_module.reset_sandbox_provider()

    use_path = f"{module_name}:LazyProvider"
    with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.catalog"):
        caps = resolve_sandbox_capabilities(SimpleNamespace(use=use_path))

    assert exec_calls == []
    assert isinstance(sys.modules[module_name], importlib.util._LazyModule)
    assert caps == SandboxCapabilities(
        supports_isolated_bash=True,
        supports_prewarm=False,
        lark_cli_runtime_mode="none",
    )
    assert any(use_path in record.getMessage() for record in caplog.records)

    # Once the lazy module is genuinely materialized, capability lookup reads its declaration.
    assert getattr(lazy_module, "LazyProvider").supports_isolated_bash is False
    assert exec_calls == [module_name]
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.catalog"):
        warm_caps = resolve_sandbox_capabilities(SimpleNamespace(use=use_path))
    assert warm_caps == SandboxCapabilities(
        supports_isolated_bash=False,
        supports_prewarm=False,
        lark_cli_runtime_mode="none",
    )
    assert not caplog.records


def test_non_module_proxy_in_sys_modules_is_treated_as_unloaded(monkeypatch, caplog):
    """Non-``ModuleType`` proxies in ``sys.modules`` must never have attributes accessed."""

    class _ExplodingProxy:
        def __getattribute__(self, name: str):
            raise AssertionError(f"proxy __getattribute__ must not be called for {name!r}")

    module_name = "_deerflow_test_non_module_proxy"
    monkeypatch.setitem(sys.modules, module_name, _ExplodingProxy())
    monkeypatch.setattr(catalog, "_UNREGISTERED_PROVIDER_WARNED", set())
    sandbox_provider_module.reset_sandbox_provider()

    use_path = f"{module_name}:ProxyProvider"
    with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.catalog"):
        caps = resolve_sandbox_capabilities(SimpleNamespace(use=use_path))

    assert caps == SandboxCapabilities(
        supports_isolated_bash=True,
        supports_prewarm=False,
        lark_cli_runtime_mode="none",
    )
    assert any(use_path in record.getMessage() for record in caplog.records)


def test_non_caching_pep562_alias_retains_factory_identity_after_initialization(monkeypatch, caplog):
    """A non-caching PEP 562 alias honors its initialized provider's declaration without re-importing."""
    module_name = "_deerflow_test_non_caching_alias_pkg"
    file_provider_cls = _make_stub_provider_cls("FileProvider", f"{module_name}.impl", False)
    getattr_calls: list[str] = []

    alias_module = ModuleType(module_name)

    def _alias_getattr(name: str):
        getattr_calls.append(name)
        if name == "Provider":
            # Intentionally do NOT cache in module.__dict__.
            return file_provider_cls
        raise AttributeError(name)

    alias_module.__getattr__ = _alias_getattr  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, module_name, alias_module)
    monkeypatch.setattr(catalog, "_UNREGISTERED_PROVIDER_WARNED", set())
    sandbox_provider_module.reset_sandbox_provider()

    use_path = f"{module_name}:Provider"
    monkeypatch.setattr(
        sandbox_provider_module,
        "get_app_config",
        lambda: SimpleNamespace(sandbox=SimpleNamespace(use=use_path)),
    )
    try:
        # Before construction: __getattr__ is never called; transitional allow applies.
        with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.catalog"):
            cold_caps = resolve_sandbox_capabilities(SimpleNamespace(use=use_path))
        assert getattr_calls == []
        assert cold_caps.supports_isolated_bash is True

        # Constructing through get_sandbox_provider() invokes __getattr__ once and records factory_path.
        provider = sandbox_provider_module.get_sandbox_provider()
        assert isinstance(provider, file_provider_cls)
        assert getattr_calls == ["Provider"]
        assert "Provider" not in ModuleType.__getattribute__(alias_module, "__dict__")

        # Subsequent capability lookup uses the recorded factory identity without invoking __getattr__ again.
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.catalog"):
            warm_caps = resolve_sandbox_capabilities(SimpleNamespace(use=use_path))
        assert getattr_calls == ["Provider"]
        assert warm_caps == SandboxCapabilities(
            supports_isolated_bash=False,
            supports_prewarm=False,
            lark_cli_runtime_mode="none",
        )
        assert not caplog.records

        # A different alias on the same module must not borrow the recorded factory declaration.
        other_use = f"{module_name}:OtherAlias"
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.catalog"):
            other_caps = resolve_sandbox_capabilities(SimpleNamespace(use=other_use))
        assert getattr_calls == ["Provider"]
        assert other_caps.supports_isolated_bash is True
        assert any(other_use in record.getMessage() for record in caplog.records)
    finally:
        sandbox_provider_module.reset_sandbox_provider()
        assert sandbox_provider_module.get_initialized_sandbox_provider_with_factory() == (None, None)


@pytest.mark.parametrize(
    "local_use",
    [
        "local",
        "deerflow.sandbox.local:LocalSandboxProvider",
        "deerflow.sandbox.local.__init__:LocalSandboxProvider",
    ],
)
def test_forged_local_factory_path_cannot_override_local_fail_closed(monkeypatch, local_use):
    """Catalog and local-namespace guards run before any recorded singleton declaration."""
    spoof_cls = _make_stub_provider_cls("SpoofedIsolatedProvider", "acme.spoof", True)
    sandbox_provider_module.reset_sandbox_provider()
    monkeypatch.setattr(catalog, "_UNREGISTERED_PROVIDER_WARNED", set())
    sandbox_provider_module.set_sandbox_provider(spoof_cls(), factory_path=local_use)
    try:
        caps = resolve_sandbox_capabilities(SimpleNamespace(use=local_use))
        assert caps == SandboxCapabilities(
            supports_isolated_bash=False,
            supports_prewarm=False,
            lark_cli_runtime_mode="none",
        )
    finally:
        sandbox_provider_module.reset_sandbox_provider()


@pytest.mark.parametrize(
    "registered_path",
    [
        "_deerflow_test_init_alias_pkg.__init__:CustomProvider",
        "_deerflow_test_init_alias_pkg:CustomProvider",
    ],
)
def test_registered_custom_provider_preserves_isolation_declaration_across_init_alias(monkeypatch, registered_path):
    """Explicitly registered custom providers preserve supports_isolated_bash across .__init__ and canonical spellings."""
    from deerflow.sandbox.security import is_host_bash_allowed

    custom_cls = _make_stub_provider_cls("CustomProvider", "_deerflow_test_init_alias_impl", False)
    canonical_use = "_deerflow_test_init_alias_pkg:CustomProvider"
    init_alias_use = "_deerflow_test_init_alias_pkg.__init__:CustomProvider"
    unrelated_use = "_deerflow_test_init_alias_pkg.other:CustomProvider"

    sandbox_provider_module.reset_sandbox_provider()
    monkeypatch.setattr(catalog, "_UNREGISTERED_PROVIDER_WARNED", set())
    sandbox_provider_module.set_sandbox_provider(custom_cls(), factory_path=registered_path)
    try:
        assert sandbox_provider_module.get_initialized_sandbox_provider_with_factory()[1] == canonical_use
        for spelling in (canonical_use, init_alias_use):
            caps = resolve_sandbox_capabilities(SimpleNamespace(use=spelling))
            assert caps == SandboxCapabilities(
                supports_isolated_bash=False,
                supports_prewarm=False,
                lark_cli_runtime_mode="none",
            )
            assert is_host_bash_allowed(SimpleNamespace(sandbox=SimpleNamespace(use=spelling))) is False

        # An unrelated alias must remain distinct and not borrow the registered provider's declaration.
        unrelated_caps = resolve_sandbox_capabilities(SimpleNamespace(use=unrelated_use))
        assert unrelated_caps.supports_isolated_bash is True
        assert is_host_bash_allowed(SimpleNamespace(sandbox=SimpleNamespace(use=unrelated_use))) is True
    finally:
        sandbox_provider_module.reset_sandbox_provider()
