"""Offline contracts for the persistent extension overlay directory."""

from __future__ import annotations

import importlib.metadata
import json
import os
import re
import shutil
import site
import subprocess
import sys
from pathlib import Path

import pytest
from packaging.requirements import Requirement

from deerflow.extensions import overlay
from deerflow.extensions.cli import main as extensions_main
from deerflow.extensions.loader import ExtensionLoadError, ExtensionSpec, load_extensions
from deerflow.extensions.manager import ExtensionManager

BACKEND_DIR = Path(__file__).resolve().parents[1]
DEMO_MODULE = """CALLS = 0
LAST_CONFIG = None


def install(registry, config):
    global CALLS, LAST_CONFIG
    CALLS += 1
    LAST_CONFIG = config
    return None
"""

DEFAULT_REQUIRES = (
    "deerflow-extension-api>=0.1",
    "demo-dep>=2",
    'pytest>=8; extra == "dev"',
)
HOST_PACKAGES = {"deerflow-extension-api": overlay._Package("0.2.0"), "deerflow-harness": overlay._Package("2.3.0")}
# Top-level modules the fake installer writes. Only these are evicted from
# sys.modules: a prefix match on "deerflow_extension_" would also drop the
# public `deerflow_extension_api` contract and split its classes in two.
_FAKE_MODULES: set[str] = set()


@pytest.fixture
def overlay_env(monkeypatch, tmp_path):
    root = tmp_path / "overlay"
    monkeypatch.setenv(overlay.OVERLAY_ENV, str(root))
    monkeypatch.setenv(overlay.INSTALLER_ENV, "tester@ci")
    monkeypatch.setattr(overlay, "_host_packages", lambda backend_dir: dict(HOST_PACKAGES))
    overlay._ACTIVATED.clear()
    saved_path = list(sys.path)
    yield root
    sys.path[:] = saved_path
    overlay._ACTIVATED.clear()
    for name in _FAKE_MODULES:
        sys.modules.pop(name, None)
    _FAKE_MODULES.clear()


def _write_project(tmp_path: Path, config: str | None = None) -> tuple[Path, Path]:
    project = tmp_path / "project"
    project.mkdir()
    (project / "backend").mkdir()
    (project / "backend" / "pyproject.toml").write_text('[project]\nname = "overlay-test"\n', encoding="utf-8")
    config_path = project / "config.yaml"
    config_path.write_text(
        config if config is not None else "log_level: info\nplugins:\n  - name: baked\n    package: deerflow-extension-baked\n    use: baked_extension:install\n    enabled: true\n",
        encoding="utf-8",
    )
    return project, config_path


def _write_dist(
    target: Path,
    *,
    name: str,
    version: str,
    requires: tuple[str, ...],
    module: str | None = None,
    entry: tuple[str, str] | None = None,
) -> Path:
    if module is not None:
        package_dir = target / module
        package_dir.mkdir(parents=True, exist_ok=True)
        (package_dir / "__init__.py").write_text(DEMO_MODULE, encoding="utf-8")
        _FAKE_MODULES.add(module)
    dist_info_name = f"{name.replace('-', '_')}-{version}.dist-info"
    dist_info = target / dist_info_name
    dist_info.mkdir(parents=True, exist_ok=True)
    metadata_lines = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    metadata_lines.extend(f"Requires-Dist: {require}" for require in requires)
    (dist_info / "METADATA").write_text("\n".join(metadata_lines) + "\n", encoding="utf-8")
    if module is not None:
        entry_name, use = entry or (module.replace("deerflow_extension_", ""), f"{module}:install")
        (dist_info / "entry_points.txt").write_text(f"[deerflow.extensions]\n{entry_name} = {use}\n", encoding="utf-8")
        (dist_info / "RECORD").write_text(
            f"{module}/__init__.py,sha256=ZGVtbw==,{len(DEMO_MODULE)}\n{dist_info_name}/RECORD,,\n",
            encoding="utf-8",
        )
    return dist_info


def _installer(packages: dict[str, dict[str, object]], calls: list[list[str]]):
    def run(command: list[str], cwd: Path) -> None:
        calls.append(command)
        target = Path(command[command.index("--target") + 1])
        if "--no-deps" in command:
            requested = Requirement(command[-1]).name
            spec = packages[requested]
            _write_dist(
                target,
                name=spec.get("name", requested),
                version=str(spec["version"]),
                requires=tuple(spec.get("requires", DEFAULT_REQUIRES)),
                module=spec.get("module", "deerflow_extension_demo"),
                entry=spec.get("entry"),
            )
        else:
            for dependency in command[command.index("--") + 1 :]:
                dep_name = Requirement(dependency).name
                spec = packages.get(dep_name, {"version": "2.0.0"})
                _write_dist(target, name=dep_name, version=str(spec["version"]), requires=tuple(spec.get("requires", ())))

    return run


def _default_packages() -> dict[str, dict[str, object]]:
    return {
        "deerflow-extension-demo": {
            "version": "1.2.3",
            "requires": DEFAULT_REQUIRES,
            "module": "deerflow_extension_demo",
        },
        "demo-dep": {"version": "2.0.0"},
    }


def _installer_with_entry_points(body: str):
    """Fake installer that replaces the extension's ``entry_points.txt``."""
    base = _installer(_default_packages(), [])

    def run(command: list[str], cwd: Path) -> None:
        base(command, cwd)
        if "--no-deps" not in command:
            return
        target = Path(command[command.index("--target") + 1])
        for dist_info in target.glob("*.dist-info"):
            entry_points = dist_info / "entry_points.txt"
            if entry_points.is_file():
                entry_points.write_text(body, encoding="utf-8")

    return run


def _manifest(root: Path) -> dict:
    return json.loads((root / "manifest.json").read_text(encoding="utf-8"))


def test_overlay_install_records_provenance_and_keeps_config_yaml(overlay_env, tmp_path, monkeypatch):
    project, config_path = _write_project(tmp_path)
    original_config = config_path.read_text(encoding="utf-8")
    calls: list[list[str]] = []
    monkeypatch.setattr(overlay, "_run_uv", _installer(_default_packages(), calls))
    manager = ExtensionManager(project, config_path=config_path)

    installed = manager.install("deerflow-extension-demo==1.2.3", yes=True)

    assert installed.name == "demo"
    assert installed.distribution == "deerflow-extension-demo"
    assert installed.use == "deerflow_extension_demo:install"
    # config.yaml stays operator-owned; the manifest owns the runtime entry.
    assert config_path.read_text(encoding="utf-8") == original_config

    assert "--no-deps" in calls[0]
    assert "--no-config" in calls[0], "the host project's resolver settings must not reach an overlay install"
    assert calls[0][-1] == "deerflow-extension-demo==1.2.3"
    assert calls[1][-2:] == ["--", "demo-dep>=2"]

    manifest = _manifest(overlay_env)
    entry = manifest["extensions"][0]
    assert entry["name"] == "demo"
    assert entry["package"] == "deerflow-extension-demo"
    assert entry["version"] == "1.2.3"
    assert entry["enabled"] is True
    assert entry["required"] is False
    assert entry["config"] == {}
    assert entry["artifact_sha256"] == overlay._artifact_sha256(overlay_env / "installs" / "deerflow-extension-demo" / "site-packages" / "deerflow_extension_demo-1.2.3.dist-info")
    assert len(entry["artifact_sha256"]) == 64
    assert entry["installed_by"] == "tester@ci"
    assert entry["dependencies"] == {"demo-dep": "2.0.0"}
    site_dir = overlay_env / entry["site_packages"]
    assert (site_dir / "demo_dep-2.0.0.dist-info" / "METADATA").is_file()
    assert list((overlay_env / ".staging").glob("ext-*")) == []

    configured = manager.list_configured()
    assert [item.name for item in configured] == ["baked", "demo"]
    overlay_entry = configured[1]
    assert overlay_entry.version == "1.2.3"
    assert overlay_entry.artifact_sha256 == entry["artifact_sha256"]
    assert overlay_entry.installed_by == "tester@ci"
    assert overlay_entry.dependencies == {"demo-dep": "2.0.0"}
    assert overlay_entry.origin == "overlay"
    assert configured[0].origin is None

    manager.set_enabled("demo", enabled=False)
    manager.set_config("demo", {"agents": ["lead"]})
    configured = ExtensionManager(project, config_path=config_path).list_configured()
    assert configured[1].enabled is False
    assert configured[1].config == {"agents": ["lead"]}

    manager.remove("demo")
    assert manager.list_configured() == (configured[0],)
    assert not (overlay_env / "installs" / "deerflow-extension-demo").exists()
    assert config_path.read_text(encoding="utf-8") == original_config


def test_cli_list_json_exposes_overlay_provenance(overlay_env, tmp_path, monkeypatch, capsys):
    project, _ = _write_project(tmp_path)
    monkeypatch.setenv("DEER_FLOW_PROJECT_ROOT", str(project))
    monkeypatch.delenv("DEER_FLOW_CONFIG_PATH", raising=False)
    monkeypatch.setattr(overlay, "_run_uv", _installer(_default_packages(), []))
    ExtensionManager(project).install("deerflow-extension-demo==1.2.3", yes=True)

    assert extensions_main(["list", "--json"]) == 0
    inventory = json.loads(capsys.readouterr().out)

    assert inventory[0] == {
        "name": "baked",
        "package": "deerflow-extension-baked",
        "entry_point": "baked_extension:install",
        "enabled": True,
        "required": False,
    }
    assert inventory[1] == {
        "name": "demo",
        "package": "deerflow-extension-demo",
        "entry_point": "deerflow_extension_demo:install",
        "enabled": True,
        "required": False,
        "origin": "overlay",
        "version": "1.2.3",
        "artifact_sha256": inventory[1]["artifact_sha256"],
        "installed_by": "tester@ci",
        "dependencies": {"demo-dep": "2.0.0"},
    }
    assert len(inventory[1]["artifact_sha256"]) == 64


def test_cli_config_replaces_the_overlay_entry_config(overlay_env, tmp_path, monkeypatch, capsys):
    project, config_path = _write_project(tmp_path)
    original_config = config_path.read_text(encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_PROJECT_ROOT", str(project))
    monkeypatch.delenv("DEER_FLOW_CONFIG_PATH", raising=False)
    monkeypatch.setattr(overlay, "_run_uv", _installer(_default_packages(), []))
    ExtensionManager(project).install("deerflow-extension-demo==1.2.3", yes=True)

    assert extensions_main(["config", "demo", '{"enabled": true, "agents": ["lead"]}']) == 0
    assert "Restart DeerFlow" in capsys.readouterr().out
    assert _manifest(overlay_env)["extensions"][0]["config"] == {"enabled": True, "agents": ["lead"]}

    monkeypatch.setenv("DEER_FLOW_EXTENSION_NAME", "demo")
    monkeypatch.setenv("DEER_FLOW_EXTENSION_CONFIG", '{"enabled": false}')
    assert extensions_main(["config", "--name-env", "--config-env", "demo", "__deerflow_extension_config__"]) == 0
    capsys.readouterr()
    assert _manifest(overlay_env)["extensions"][0]["config"] == {"enabled": False}

    assert extensions_main(["config", "demo", "[1, 2]"]) == 1
    assert "extension config must be a JSON object" in capsys.readouterr().err
    assert extensions_main(["config", "demo", "{not json"]) == 1
    assert "extension config must be a JSON object" in capsys.readouterr().err
    assert _manifest(overlay_env)["extensions"][0]["config"] == {"enabled": False}
    assert config_path.read_text(encoding="utf-8") == original_config


def test_overlay_install_rejects_a_host_dependency_conflict(overlay_env, tmp_path, monkeypatch):
    project, _ = _write_project(tmp_path)
    monkeypatch.setattr(overlay, "_run_uv", _installer(_default_packages(), []))
    monkeypatch.setattr(overlay, "_host_packages", lambda backend_dir: {**HOST_PACKAGES, "demo-dep": overlay._Package("1.0.0")})

    with pytest.raises(ValueError, match="host provides demo-dep 1.0.0"):
        ExtensionManager(project).install("deerflow-extension-demo==1.2.3", yes=True)
    assert not (overlay_env / "manifest.json").exists()
    assert not (overlay_env / "installs" / "deerflow-extension-demo").exists()


def test_overlay_install_rejects_a_distribution_the_host_already_provides(overlay_env, tmp_path, monkeypatch):
    project, _ = _write_project(tmp_path)
    calls: list[list[str]] = []
    monkeypatch.setattr(overlay, "_run_uv", _installer(_default_packages(), calls))
    monkeypatch.setattr(overlay, "_host_packages", lambda backend_dir: {**HOST_PACKAGES, "deerflow-extension-demo": overlay._Package("1.0.0")})

    # The host's copy wins on sys.path, so this would record a version the
    # Gateway never imports. Refused before anything is downloaded.
    with pytest.raises(ValueError, match="host environment already provides deerflow-extension-demo 1.0.0"):
        ExtensionManager(project).install("deerflow-extension-demo==1.2.3", yes=True)
    assert calls == []
    assert not (overlay_env / "manifest.json").exists()


def test_overlay_install_rejects_a_distribution_another_extension_already_provides(overlay_env, tmp_path, monkeypatch):
    project, _ = _write_project(tmp_path)
    packages = {
        "deerflow-extension-other": {
            "version": "1.0.0",
            "requires": ("deerflow-extension-demo>=1",),
            "module": "deerflow_extension_other",
        },
        "deerflow-extension-demo": {"version": "1.2.3", "requires": ()},
    }
    calls: list[list[str]] = []
    monkeypatch.setattr(overlay, "_run_uv", _installer(packages, calls))
    manager = ExtensionManager(project)
    manager.install("deerflow-extension-other==1.0.0", yes=True)
    before = (overlay_env / "manifest.json").read_text(encoding="utf-8")

    with pytest.raises(ValueError, match="an installed overlay extension already provides deerflow-extension-demo 1.2.3"):
        manager.install("deerflow-extension-demo==1.2.3", yes=True)

    assert len(calls) == 2, "the refused install must not download anything"
    assert (overlay_env / "manifest.json").read_text(encoding="utf-8") == before
    assert not (overlay_env / "installs" / "deerflow-extension-demo").exists()


def test_overlay_install_rejects_a_conflict_with_an_installed_overlay_extension(overlay_env, tmp_path, monkeypatch):
    project, _ = _write_project(tmp_path)
    monkeypatch.setattr(overlay, "_run_uv", _installer(_default_packages(), []))
    ExtensionManager(project).install("deerflow-extension-demo==1.2.3", yes=True)

    conflicting = {
        "deerflow-extension-other": {
            "version": "1.0.0",
            "requires": ("demo-dep<2",),
            "module": "deerflow_extension_other",
        },
        "demo-dep": {"version": "2.0.0"},
    }
    monkeypatch.setattr(overlay, "_run_uv", _installer(conflicting, []))

    with pytest.raises(ValueError, match="installed overlay extension provides demo-dep 2.0.0"):
        ExtensionManager(project).install("deerflow-extension-other==1.0.0", yes=True)
    manifest = _manifest(overlay_env)
    assert [entry["package"] for entry in manifest["extensions"]] == ["deerflow-extension-demo"]
    assert not (overlay_env / "installs" / "deerflow-extension-other").exists()


def test_overlay_install_reuses_a_compatible_existing_overlay_dependency(overlay_env, tmp_path, monkeypatch):
    project, _ = _write_project(tmp_path)
    monkeypatch.setattr(overlay, "_run_uv", _installer(_default_packages(), []))
    manager = ExtensionManager(project)
    manager.install("deerflow-extension-demo==1.2.3", yes=True)

    compatible = {
        "deerflow-extension-other": {
            "version": "1.0.0",
            "requires": ("demo-dep>=2",),
            "module": "deerflow_extension_other",
        },
        "demo-dep": {"version": "2.0.0"},
    }
    calls: list[list[str]] = []
    monkeypatch.setattr(overlay, "_run_uv", _installer(compatible, calls))
    manager.install("deerflow-extension-other==1.0.0", yes=True)

    assert len(calls) == 1
    assert "--no-deps" in calls[0]
    manifest = _manifest(overlay_env)
    assert manifest["extensions"][1]["dependencies"] == {}


@pytest.mark.parametrize(
    ("requirement", "expected"),
    [
        ("deerflow-extension-demo>=1.2", None),
        ("deerflow-extension-demo<1.2", "an installed overlay extension provides deerflow-extension-demo 1.2.3"),
    ],
)
def test_overlay_install_reuses_or_rejects_another_extension_package(overlay_env, tmp_path, monkeypatch, requirement, expected):
    project, _ = _write_project(tmp_path)
    monkeypatch.setattr(overlay, "_run_uv", _installer(_default_packages(), []))
    manager = ExtensionManager(project)
    manager.install("deerflow-extension-demo==1.2.3", yes=True)

    dependent = {
        "deerflow-extension-other": {
            "version": "1.0.0",
            "requires": (requirement,),
            "module": "deerflow_extension_other",
        },
        "deerflow-extension-demo": {"version": "1.2.3", "requires": ()},
    }
    calls: list[list[str]] = []
    monkeypatch.setattr(overlay, "_run_uv", _installer(dependent, calls))

    if expected is None:
        manager.install("deerflow-extension-other==1.0.0", yes=True)
        assert len(calls) == 1, "the installed extension's own package is reused, not downloaded again"
        assert _manifest(overlay_env)["extensions"][1]["dependencies"] == {}
    else:
        with pytest.raises(ValueError, match=expected):
            manager.install("deerflow-extension-other==1.0.0", yes=True)
        assert [entry["package"] for entry in _manifest(overlay_env)["extensions"]] == ["deerflow-extension-demo"]


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        (("other", "deerflow_extension_demo:install"), "entry point deerflow_extension_demo:install is already provided by overlay extension deerflow-extension-other"),
        (("demo", "deerflow_extension_other:install"), "extension name 'demo' is already used by overlay extension deerflow-extension-other"),
    ],
)
def test_overlay_install_rejects_an_identity_an_installed_extension_owns(overlay_env, tmp_path, monkeypatch, entry, expected):
    project, _ = _write_project(tmp_path)
    packages = {
        "deerflow-extension-other": {
            "version": "1.0.0",
            "requires": (),
            "module": "deerflow_extension_other",
            "entry": entry,
        }
    }
    monkeypatch.setattr(overlay, "_run_uv", _installer(packages, []))
    manager = ExtensionManager(project)
    manager.install("deerflow-extension-other==1.0.0", yes=True)
    before = (overlay_env / "manifest.json").read_text(encoding="utf-8")

    monkeypatch.setattr(overlay, "_run_uv", _installer(_default_packages(), []))
    with pytest.raises(ValueError, match=expected):
        manager.install("deerflow-extension-demo==1.2.3", yes=True)

    assert (overlay_env / "manifest.json").read_text(encoding="utf-8") == before
    assert not (overlay_env / "installs" / "deerflow-extension-demo").exists()


def test_overlay_install_rejects_a_distribution_config_yaml_already_configures(overlay_env, tmp_path, monkeypatch):
    project, _ = _write_project(
        tmp_path,
        "plugins:\n  - name: demo\n    package: deerflow-extension-demo\n    use: deerflow_extension_demo:install\n",
    )
    calls: list[list[str]] = []
    monkeypatch.setattr(overlay, "_run_uv", _installer(_default_packages(), calls))

    with pytest.raises(ValueError, match="config.yaml already configures deerflow-extension-demo"):
        ExtensionManager(project).install("deerflow-extension-demo==1.2.3", yes=True)
    assert calls == []
    assert not (overlay_env / "manifest.json").exists()


def test_overlay_install_and_upgrade_transitions(overlay_env, tmp_path, monkeypatch):
    project, config_path = _write_project(tmp_path)
    manager = ExtensionManager(project, config_path=config_path)
    packages = _default_packages()
    monkeypatch.setattr(overlay, "_run_uv", _installer(packages, []))

    with pytest.raises(ValueError):
        manager.install("deerflow-extension-demo==1.2.3", yes=True, replace=True)
    manager.install("deerflow-extension-demo==1.2.3", yes=True)
    with pytest.raises(FileExistsError):
        manager.install("deerflow-extension-demo==1.2.3", yes=True)

    manager.set_enabled("demo", enabled=False)
    manager.set_config("demo", {"enabled": False, "agents": ["lead"]})
    packages["deerflow-extension-demo"]["version"] = "1.3.0"
    manager.upgrade("deerflow-extension-demo==1.3.0", yes=True)

    manifest = _manifest(overlay_env)
    assert len(manifest["extensions"]) == 1
    entry = manifest["extensions"][0]
    assert entry["version"] == "1.3.0"
    assert entry["enabled"] is False
    assert entry["config"] == {"enabled": False, "agents": ["lead"]}


@pytest.mark.parametrize(
    ("new_requires", "expected"),
    [
        (("demo-dep<2",), "overlay extension deerflow-extension-other requires demo-dep>=2, but this upgrade would replace demo-dep 2.0.0 with 1.0.0"),
        ((), "overlay extension deerflow-extension-other requires demo-dep>=2, but this upgrade would replace demo-dep 2.0.0 with nothing"),
    ],
)
def test_upgrade_refuses_to_pull_a_shared_dependency_from_under_another_extension(overlay_env, tmp_path, monkeypatch, new_requires, expected):
    project, _ = _write_project(tmp_path)
    packages = _default_packages()
    monkeypatch.setattr(overlay, "_run_uv", _installer(packages, []))
    manager = ExtensionManager(project)
    manager.install("deerflow-extension-demo==1.2.3", yes=True)
    packages["deerflow-extension-other"] = {"version": "1.0.0", "requires": ("demo-dep>=2",), "module": "deerflow_extension_other"}
    manager.install("deerflow-extension-other==1.0.0", yes=True)
    before_manifest = (overlay_env / "manifest.json").read_text(encoding="utf-8")
    before_metadata = overlay_env / "installs" / "deerflow-extension-demo" / "site-packages" / "deerflow_extension_demo-1.2.3.dist-info" / "METADATA"
    assert before_metadata.is_file()

    # The upgrade replaces the demo directory, which is where the other
    # extension's demo-dep comes from.
    packages["deerflow-extension-demo"] = {"version": "1.3.0", "requires": new_requires, "module": "deerflow_extension_demo"}
    packages["demo-dep"] = {"version": "1.0.0"}
    monkeypatch.setattr(overlay, "_run_uv", _installer(packages, []))

    with pytest.raises(ValueError, match=re.escape(expected)):
        manager.upgrade("deerflow-extension-demo==1.3.0", yes=True)

    assert (overlay_env / "manifest.json").read_text(encoding="utf-8") == before_manifest
    assert before_metadata.is_file()
    assert not list((overlay_env / "installs").glob(".deerflow-extension-demo.backup-*"))
    assert not list((overlay_env / ".staging").glob("ext-*"))
    assert overlay.activate_overlay() == []


def test_upgrade_keeps_a_shared_dependency_another_extension_relies_on(overlay_env, tmp_path, monkeypatch):
    project, _ = _write_project(tmp_path)
    packages = _default_packages()
    monkeypatch.setattr(overlay, "_run_uv", _installer(packages, []))
    manager = ExtensionManager(project)
    manager.install("deerflow-extension-demo==1.2.3", yes=True)
    packages["deerflow-extension-other"] = {"version": "1.0.0", "requires": ("demo-dep>=2",), "module": "deerflow_extension_other"}
    manager.install("deerflow-extension-other==1.0.0", yes=True)

    packages["deerflow-extension-demo"]["version"] = "1.3.0"
    manager.upgrade("deerflow-extension-demo==1.3.0", yes=True)

    manifest = _manifest(overlay_env)
    assert [entry["version"] for entry in manifest["extensions"]] == ["1.3.0", "1.0.0"]
    assert manifest["extensions"][0]["dependencies"] == {"demo-dep": "2.0.0"}
    assert overlay.activate_overlay() == []


def test_upgrade_checks_dependents_on_the_extension_package_itself(overlay_env, tmp_path, monkeypatch):
    project, _ = _write_project(tmp_path)
    packages = {
        "deerflow-extension-demo": {"version": "1.2.3", "requires": (), "module": "deerflow_extension_demo"},
        "deerflow-extension-other": {"version": "1.0.0", "requires": ("deerflow-extension-demo<1.3",), "module": "deerflow_extension_other"},
    }
    calls: list[list[str]] = []
    monkeypatch.setattr(overlay, "_run_uv", _installer(packages, calls))
    manager = ExtensionManager(project)
    manager.install("deerflow-extension-demo==1.2.3", yes=True)
    manager.install("deerflow-extension-other==1.0.0", yes=True)
    assert len(calls) == 2, "the installed extension's own package is reused, not downloaded again"
    before_manifest = (overlay_env / "manifest.json").read_text(encoding="utf-8")

    packages["deerflow-extension-demo"]["version"] = "1.3.0"
    with pytest.raises(ValueError, match=re.escape("overlay extension deerflow-extension-other requires deerflow-extension-demo<1.3, but this upgrade would replace deerflow-extension-demo 1.2.3 with 1.3.0")):
        manager.upgrade("deerflow-extension-demo==1.3.0", yes=True)

    assert (overlay_env / "manifest.json").read_text(encoding="utf-8") == before_manifest
    assert overlay.activate_overlay() == []


def test_failed_upgrade_restores_the_previous_install_and_manifest(overlay_env, tmp_path, monkeypatch):
    project, _ = _write_project(tmp_path)
    packages = _default_packages()
    monkeypatch.setattr(overlay, "_run_uv", _installer(packages, []))
    manager = ExtensionManager(project)
    manager.install("deerflow-extension-demo==1.2.3", yes=True)
    before_manifest = (overlay_env / "manifest.json").read_text(encoding="utf-8")
    before_metadata = overlay_env / "installs" / "deerflow-extension-demo" / "site-packages" / "deerflow_extension_demo-1.2.3.dist-info" / "METADATA"
    assert before_metadata.is_file()

    packages["deerflow-extension-demo"]["version"] = "1.3.0"
    real_write = overlay._write_manifest
    failures = 0

    def failing_write(root: Path, data: dict) -> None:
        nonlocal failures
        failures += 1
        raise OSError("disk full")

    monkeypatch.setattr(overlay, "_write_manifest", failing_write)
    with pytest.raises(OSError, match="disk full"):
        manager.upgrade("deerflow-extension-demo==1.3.0", yes=True)
    assert failures == 1

    monkeypatch.setattr(overlay, "_write_manifest", real_write)
    assert (overlay_env / "manifest.json").read_text(encoding="utf-8") == before_manifest
    assert before_metadata.is_file()
    # The failed version left nothing behind: only the previous one is installed.
    assert not (overlay_env / "installs" / "deerflow-extension-demo" / "site-packages" / "deerflow_extension_demo-1.3.0.dist-info").exists()
    assert not list((overlay_env / "installs").glob(".deerflow-extension-demo.backup-*"))
    assert not list((overlay_env / ".staging").glob("ext-*"))
    # The previous version still loads from the overlay: the extension is
    # imported from the restored directory and its install() runs.
    assert overlay.activate_overlay() == []
    _, diagnostics = load_extensions([])
    assert [d for d in diagnostics if d.level == "error"] == []
    import deerflow_extension_demo

    assert deerflow_extension_demo.CALLS == 1


def test_overlay_activation_and_loader_merge(overlay_env, tmp_path, monkeypatch):
    project, config_path = _write_project(tmp_path)
    monkeypatch.setattr(overlay, "_run_uv", _installer(_default_packages(), []))
    ExtensionManager(project, config_path=config_path).install("deerflow-extension-demo==1.2.3", yes=True)

    _, diagnostics = load_extensions([])
    assert [d for d in diagnostics if d.level == "error"] == []
    import deerflow_extension_demo

    assert deerflow_extension_demo.CALLS == 1
    site_dir = str((overlay_env / "installs" / "deerflow-extension-demo" / "site-packages").resolve())
    assert site_dir in sys.path

    deerflow_extension_demo.CALLS = 0
    load_extensions([ExtensionSpec(use="deerflow_extension_demo:install")])
    assert deerflow_extension_demo.CALLS == 1


def test_a_fresh_process_loads_the_persisted_overlay(overlay_env, tmp_path, monkeypatch):
    """A recreated container is a fresh process that finds only the directory."""
    project, _ = _write_project(tmp_path)
    monkeypatch.setattr(overlay, "_run_uv", _installer(_default_packages(), []))
    manager = ExtensionManager(project)
    manager.install("deerflow-extension-demo==1.2.3", yes=True)
    manager.set_config("demo", {"top_k": 7})
    assert _restart() == {"calls": 1, "config": {"top_k": 7}, "errors": []}


def _restart(*, expect_other=False):
    script = (
        "import json\n"
        "from deerflow.extensions.loader import load_extensions\n"
        "_, diagnostics = load_extensions([])\n"
        "import deerflow_extension_demo\n"
        "print(json.dumps({'calls': deerflow_extension_demo.CALLS, 'config': deerflow_extension_demo.LAST_CONFIG,"
        " 'errors': [d.message for d in diagnostics if d.level == 'error']}))\n"
    )

    if expect_other:
        script += "import deerflow_extension_other\nassert deerflow_extension_other.CALLS == 1\n"
    completed = subprocess.run([sys.executable, "-c", script], env=dict(os.environ), capture_output=True, text=True, check=False, timeout=120)

    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout.splitlines()[-1])


def test_config_yaml_entry_wins_over_an_overlay_spec_and_is_reported(overlay_env, tmp_path, monkeypatch):
    project, config_path = _write_project(tmp_path)
    monkeypatch.setattr(overlay, "_run_uv", _installer(_default_packages(), []))
    manager = ExtensionManager(project, config_path=config_path)
    manager.install("deerflow-extension-demo==1.2.3", yes=True)

    # The operator may add an overriding entry after installation.
    config_path.write_text("plugins:\n  - name: baked-demo\n    package: deerflow-extension-baked\n    use: deerflow_extension_demo:install\n    enabled: true\n", encoding="utf-8")
    _, diagnostics = load_extensions([ExtensionSpec.model_validate({"name": "baked-demo", "package": "deerflow-extension-baked", "use": "deerflow_extension_demo:install"})])

    import deerflow_extension_demo

    assert deerflow_extension_demo.CALLS == 1, "the config entry loads; the shadowed overlay entry does not"
    assert any(d.level == "warning" and d.source == "overlay" and "overlay extension demo is ignored because deerflow_extension_demo:install is already configured" in d.message for d in diagnostics)
    assert [item.name for item in manager.list_configured()] == ["baked-demo"]

    # The identifier names the entry that loads, so the mutation lands there.
    manager.set_enabled("deerflow_extension_demo:install", enabled=False)
    assert "enabled: false" in config_path.read_text(encoding="utf-8")
    assert _manifest(overlay_env)["extensions"][0]["enabled"] is True


def test_overlay_manifest_specs_that_cannot_resolve_report_diagnostics(overlay_env, tmp_path, monkeypatch):
    project, config_path = _write_project(tmp_path)
    monkeypatch.setattr(overlay, "_run_uv", _installer(_default_packages(), []))
    ExtensionManager(project, config_path=config_path).install("deerflow-extension-demo==1.2.3", yes=True)
    manifest = _manifest(overlay_env)
    manifest["extensions"][0]["use"] = "missing_overlay_module:install"
    (overlay_env / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    _, diagnostics = load_extensions([])

    assert any("could not resolve extension entry point" in d.message and "missing_overlay_module" in d.message for d in diagnostics)


def test_overlay_reports_requirements_the_host_cannot_satisfy(overlay_env, tmp_path, monkeypatch):
    project, config_path = _write_project(tmp_path)
    monkeypatch.setattr(overlay, "_run_uv", _installer(_default_packages(), []))
    ExtensionManager(project, config_path=config_path).install("deerflow-extension-demo==1.2.3", yes=True)
    manifest = _manifest(overlay_env)
    manifest["extensions"][0]["requires"] = ["missing-host-package>=9"]
    (overlay_env / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    issues = overlay.activate_overlay()

    assert any("requires missing-host-package>=9" in issue.message and not issue.required for issue in issues)
    _, diagnostics = load_extensions([])
    assert any(d.level == "warning" and d.source == "overlay" for d in diagnostics)
    assert "deerflow_extension_demo" not in sys.modules


def test_overlay_required_compatibility_failure_stops_startup(overlay_env, tmp_path, monkeypatch):
    project, config_path = _write_project(tmp_path)
    monkeypatch.setattr(overlay, "_run_uv", _installer(_default_packages(), []))
    ExtensionManager(project, config_path=config_path).install("deerflow-extension-demo==1.2.3", yes=True, required=True)
    manifest = _manifest(overlay_env)
    manifest["extensions"][0]["requires"] = ["missing-host-package>=9"]
    (overlay_env / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ExtensionLoadError, match="missing-host-package>=9"):
        load_extensions([])


def test_disabled_overlay_extension_never_stops_startup(overlay_env, tmp_path, monkeypatch):
    project, config_path = _write_project(tmp_path)
    monkeypatch.setattr(overlay, "_run_uv", _installer(_default_packages(), []))
    manager = ExtensionManager(project, config_path=config_path)
    manager.install("deerflow-extension-demo==1.2.3", yes=True, required=True)
    manifest = _manifest(overlay_env)
    manifest["extensions"][0]["requires"] = ["missing-host-package>=9"]
    (overlay_env / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ExtensionLoadError):
        load_extensions([])

    # Disabling is the way back to a starting Gateway, as it is for a
    # configured plugin, so a disabled entry reports nothing.
    manager.set_enabled("demo", enabled=False)
    _, diagnostics = load_extensions([])
    assert diagnostics == []
    assert "deerflow_extension_demo" not in sys.modules

    manager.set_enabled("demo", enabled=True)
    with pytest.raises(ExtensionLoadError, match="missing-host-package>=9"):
        load_extensions([])


def test_malformed_manifest_is_reported_without_raising(overlay_env):
    overlay_env.mkdir(parents=True, exist_ok=True)
    (overlay_env / "manifest.json").write_text("{not json", encoding="utf-8")
    issues = overlay.activate_overlay()
    assert [issue.message for issue in issues] == ["extension overlay manifest is unreadable"]
    assert all(not issue.required for issue in issues)
    specs, spec_issues = overlay.overlay_plugin_specs()
    assert specs == []
    assert [issue.message for issue in spec_issues] == ["extension overlay manifest is unreadable"]


def test_host_packages_read_the_runtime_interpreter_without_the_overlay(monkeypatch, tmp_path):
    overlay_only = tmp_path / "overlay-site"
    _write_dist(overlay_only, name="overlay-only-package", version="9.9.9", requires=())
    saved_path = list(sys.path)
    site.addsitedir(str(overlay_only))
    try:
        assert importlib.metadata.version("overlay-only-package") == "9.9.9"
        versions = overlay._host_packages(BACKEND_DIR)
    finally:
        sys.path[:] = saved_path

    assert "overlay-only-package" not in versions
    for name in ("packaging", "pytest", "deerflow-extension-api"):
        assert versions[name].version == importlib.metadata.version(name), name
        assert versions[name].requires == tuple(importlib.metadata.requires(name) or ()), name


@pytest.mark.skipif(os.name == "nt", reason="POSIX virtualenv layout")
def test_runtime_python_prefers_the_project_virtualenv(tmp_path):
    backend_dir = tmp_path / "backend"
    python = backend_dir / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")

    assert overlay._runtime_python(backend_dir) == str(python)
    assert overlay._runtime_python(tmp_path / "missing") == sys.executable


@pytest.mark.parametrize("through_helper", [False, True])
def test_remove_preserves_required_dependents(overlay_env, tmp_path, monkeypatch, through_helper):
    project, _ = _write_project(tmp_path)
    packages = _default_packages()
    packages["helper"] = {"version": "1", "requires": ("demo-dep>=2",)}
    packages["other"] = {"version": "1", "requires": ("helper" if through_helper else "demo-dep>=2",), "module": "deerflow_extension_other"}
    monkeypatch.setattr(overlay, "_run_uv", _installer(packages, []))
    manager = ExtensionManager(project)
    manager.install("deerflow-extension-demo", yes=True)
    manager.install("other", yes=True, required=True)
    before = _manifest(overlay_env)
    with pytest.raises(ValueError, match="other requires demo-dep"):
        manager.remove("demo")
    assert _manifest(overlay_env) == before
    assert _restart(expect_other=True)["errors"] == []


def test_upgrade_can_depend_on_later_entry_at_first_start(overlay_env, tmp_path, monkeypatch):
    project, _ = _write_project(tmp_path)
    packages = _default_packages()
    packages["deerflow-extension-other"] = {"version": "1", "requires": (), "module": "deerflow_extension_other"}
    monkeypatch.setattr(overlay, "_run_uv", _installer(packages, []))
    manager = ExtensionManager(project)
    manager.install("deerflow-extension-demo", yes=True, required=True)
    manager.install("deerflow-extension-other", yes=True)
    packages["deerflow-extension-demo"].update(version="2", requires=("deerflow-extension-other>=1",))
    manager.upgrade("deerflow-extension-demo", yes=True)
    assert _restart(expect_other=True) == {"calls": 1, "config": {}, "errors": []}


def test_upgrade_cannot_shadow_later_pin_with_transitive_dependency(overlay_env, tmp_path, monkeypatch):
    project, _ = _write_project(tmp_path)
    packages = _default_packages()
    packages["deerflow-extension-demo"]["requires"] = ()
    packages["other"] = {"version": "1", "requires": ("demo-dep==1",), "module": "deerflow_extension_other"}
    packages["demo-dep"]["version"] = "1"
    install = _installer(packages, [])

    def install_with_transitive(command, cwd):
        install(command, cwd)
        if command[-1] == "helper":
            _write_dist(Path(command[command.index("--target") + 1]), name="demo-dep", version="2", requires=())

    monkeypatch.setattr(overlay, "_run_uv", install_with_transitive)
    manager = ExtensionManager(project)
    manager.install("deerflow-extension-demo", yes=True)
    manager.install("other", yes=True, required=True)
    before = _manifest(overlay_env)
    packages["deerflow-extension-demo"].update(version="2", requires=("helper",))
    packages["helper"] = {"version": "1", "requires": ("demo-dep>=1",)}
    with pytest.raises(ValueError, match="demo-dep"):
        manager.upgrade("deerflow-extension-demo", yes=True)
    assert _manifest(overlay_env) == before
    assert _restart(expect_other=True)["errors"] == []


def test_disabled_config_shadows_missing_required_overlay(overlay_env, tmp_path, monkeypatch):
    project, _ = _write_project(tmp_path)
    monkeypatch.setattr(overlay, "_run_uv", _installer(_default_packages(), []))
    ExtensionManager(project).install("deerflow-extension-demo", yes=True, required=True)
    shutil.rmtree(overlay_env / "installs")
    with pytest.raises(ExtensionLoadError, match="overlay directory is missing"):
        load_extensions([])
    _, diagnostics = load_extensions([ExtensionSpec(use="deerflow_extension_demo:install", enabled=False)])
    assert [d.level for d in diagnostics] == ["warning"]
    assert "deerflow_extension_demo" not in sys.modules


@pytest.mark.parametrize("upgrade", [False, True])
def test_discovered_name_cannot_conflict_with_granted_plugin(overlay_env, tmp_path, monkeypatch, upgrade):
    project, _ = _write_project(tmp_path, "plugins:\n  - name: baked\n    use: baked_extension:install\n    host_access:\n      evidence:\n        owners: [owner]\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    _write_dist(tmp_path, name="baked", version="1", requires=(), module="baked_extension")
    packages = _default_packages()
    monkeypatch.setattr(overlay, "_run_uv", _installer(packages, []))
    manager = ExtensionManager(project)
    if upgrade:
        manager.install("deerflow-extension-demo", yes=True)
    before = _manifest(overlay_env) if upgrade else None
    packages["deerflow-extension-demo"]["entry"] = ("baked", "deerflow_extension_demo:install")
    with pytest.raises(ValueError, match="config.yaml.*baked"):
        manager.install("deerflow-extension-demo", yes=True, replace=upgrade)
    if upgrade:
        assert _manifest(overlay_env) == before
    else:
        assert not (overlay_env / "manifest.json").exists()
    _, diagnostics = load_extensions([ExtensionSpec(name="baked", use="baked_extension:install", host_access={"evidence": {"owners": ["owner"]}})])
    import baked_extension

    assert not diagnostics
    assert baked_extension.CALLS == 1


@pytest.mark.skipif(shutil.which("make") is None or os.name != "posix", reason="needs make and a POSIX shell")
def test_make_extension_config(overlay_env, tmp_path, monkeypatch):
    project, _ = _write_project(tmp_path)
    monkeypatch.setenv("DEER_FLOW_PROJECT_ROOT", str(project))
    monkeypatch.delenv("DEER_FLOW_CONFIG_PATH", raising=False)
    monkeypatch.setattr(overlay, "_run_uv", _installer(_default_packages(), []))
    ExtensionManager(project).install("deerflow-extension-demo", yes=True)
    shutil.copyfile(BACKEND_DIR.parent / "Makefile", project / "Makefile")
    # Bypass uv's environment sync in the temporary checkout, then run the real CLI.
    uv = project / "uv"
    uv.write_text('#!/bin/sh\nwhile [ "$#" -gt 0 ] && [ "$1" != deerflow ]; do shift; done\nexec "$@"\n', encoding="utf-8", newline="\n")
    uv.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join([str(project), str(Path(sys.executable).parent), os.environ["PATH"]]))
    result = subprocess.run(["make", "extension-config", "NAME=demo", 'CONFIG={"top_k":7}'], cwd=project, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert _manifest(overlay_env)["extensions"][0]["config"] == {"top_k": 7}


@pytest.mark.parametrize("provider", ["host", "overlay"])
def test_reused_extra_requires_selected_providers_dependencies(overlay_env, tmp_path, monkeypatch, provider):
    project, _ = _write_project(tmp_path)
    packages = _default_packages()
    extra = ('review-socks>=1; extra == "socks"',)
    packages["demo-dep"]["requires"] = extra
    packages["other"] = {"version": "1", "module": "deerflow_extension_other", "requires": ("demo-dep[socks]>=2",)}
    monkeypatch.setattr(overlay, "_run_uv", _installer(packages, []))
    manager = ExtensionManager(project)
    if provider == "host":
        monkeypatch.setitem(HOST_PACKAGES, "demo-dep", overlay._Package("2", extra))
    else:
        manager.install("deerflow-extension-demo", yes=True)
    manifest = overlay_env / "manifest.json"
    before = manifest.read_bytes() if manifest.exists() else None
    with pytest.raises(ValueError, match="review-socks"):
        manager.install("other", yes=True, required=True)
    assert (manifest.read_bytes() if manifest.exists() else None) == before
    assert not (overlay_env / "installs" / "other").exists()
    monkeypatch.setitem(HOST_PACKAGES, "review-socks", overlay._Package("1"))
    manager.install("other", yes=True, required=True)
    assert _manifest(overlay_env)["extensions"][-1]["dependencies"] == {}


@pytest.mark.parametrize("required", [False, True])
def test_restart_checks_shared_helper_against_new_host(overlay_env, tmp_path, monkeypatch, required):
    project, _ = _write_project(tmp_path)
    packages = _default_packages()
    packages["demo-dep"]["requires"] = ("review-lib<2",)
    packages["other"] = {"version": "1", "module": "deerflow_extension_other", "requires": ("demo-dep>=2",)}
    monkeypatch.setitem(HOST_PACKAGES, "review-lib", overlay._Package("1"))
    monkeypatch.setattr(overlay, "_run_uv", _installer(packages, []))
    manager = ExtensionManager(project)
    manager.install("deerflow-extension-demo", yes=True)
    manager.set_enabled("demo", enabled=False)
    manager.install("other", yes=True, required=required)
    _write_dist(tmp_path, name="review-lib", version="2", requires=())
    script = """
import sys
from deerflow.extensions.loader import ExtensionLoadError, load_extensions
sys.path.insert(0, sys.argv[1])
try:
    _, diagnostics = load_extensions([])
except ExtensionLoadError as error:
    assert sys.argv[2] == "True" and "review-lib<2" in str(error)
else:
    assert sys.argv[2] == "False"
    assert any(d.level == "warning" and "review-lib<2" in d.message for d in diagnostics)
assert "deerflow_extension_other" not in sys.modules
"""
    result = subprocess.run([sys.executable, "-c", script, str(tmp_path), str(required)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("missing", ["directory", "metadata"])
def test_missing_provider_cannot_supply_a_shared_dependency(overlay_env, tmp_path, monkeypatch, missing):
    project, _ = _write_project(tmp_path)
    packages = _default_packages()
    packages["other"] = {"version": "1", "module": "deerflow_extension_other", "requires": ("demo-dep>=2",)}
    monkeypatch.setattr(overlay, "_run_uv", _installer(packages, []))
    manager = ExtensionManager(project)
    manager.install("deerflow-extension-demo", yes=True)
    site_dir = overlay_env / _manifest(overlay_env)["extensions"][0]["site_packages"]
    shutil.rmtree(site_dir if missing == "directory" else site_dir / "demo_dep-2.0.0.dist-info")
    before = (overlay_env / "manifest.json").read_bytes()
    packages["demo-dep"]["version"] = "1"
    with pytest.raises(ValueError, match="demo-dep>=2"):
        manager.install("other", yes=True, required=True)
    assert (overlay_env / "manifest.json").read_bytes() == before
    packages["demo-dep"]["version"] = "2.0.0"
    manager.install("other", yes=True, required=True)
    entry = _manifest(overlay_env)["extensions"][1]
    assert entry["dependencies"] == {"demo-dep": "2.0.0"}
    assert (overlay_env / entry["site_packages"] / "demo_dep-2.0.0.dist-info" / "METADATA").exists()


@pytest.mark.parametrize("action", ["upgrade", "remove"])
def test_provider_change_preserves_extras_selected_by_consumers(overlay_env, tmp_path, monkeypatch, action):
    project, _ = _write_project(tmp_path)
    packages = _default_packages()
    packages["other"] = {"version": "1", "module": "deerflow_extension_other", "requires": ("demo-dep[socks]>=2",)}
    monkeypatch.setattr(overlay, "_run_uv", _installer(packages, []))
    manager = ExtensionManager(project)
    manager.install("deerflow-extension-demo", yes=True)
    manager.install("other", yes=True, required=True)
    extra = ('review-socks>=1; extra == "socks"',)
    if action == "upgrade":
        packages["deerflow-extension-demo"]["version"] = "1.3.0"
        packages["demo-dep"].update(version="2.1", requires=extra)
    else:
        # Removing the first provider exposes a later copy with different extras.
        fallback = overlay_env / _manifest(overlay_env)["extensions"][1]["site_packages"]
        _write_dist(fallback, name="demo-dep", version="2.1", requires=extra)

    manifest = overlay_env / "manifest.json"
    before = manifest.read_bytes()
    with pytest.raises(ValueError, match="other.*review-socks"):
        if action == "upgrade":
            manager.upgrade("deerflow-extension-demo", yes=True)
        else:
            manager.remove("demo")
    assert manifest.read_bytes() == before
    assert _restart(expect_other=True)["errors"] == []


def test_provider_upgrade_ignores_unchanged_dependency_failures(overlay_env, tmp_path, monkeypatch):
    project, _ = _write_project(tmp_path)
    packages = _default_packages()
    packages["other"] = {"version": "1", "module": "deerflow_extension_other", "requires": ("demo-dep>=2", "review-lib<2")}
    monkeypatch.setitem(HOST_PACKAGES, "review-lib", overlay._Package("1"))
    monkeypatch.setattr(overlay, "_run_uv", _installer(packages, []))
    manager = ExtensionManager(project)
    manager.install("deerflow-extension-demo", yes=True)
    manager.install("other", yes=True)
    # The host already broke this optional extension independently of the upgrade.
    monkeypatch.setitem(HOST_PACKAGES, "review-lib", overlay._Package("2"))
    packages["deerflow-extension-demo"]["version"] = "1.3.0"
    packages["demo-dep"]["version"] = "2.1"
    manager.upgrade("deerflow-extension-demo", yes=True)
    assert _manifest(overlay_env)["extensions"][0]["dependencies"] == {"demo-dep": "2.1"}


def test_overlay_entry_point_name_keeps_case_against_config(overlay_env, tmp_path, monkeypatch):
    """``MyExt`` must not be lowercased into ``myext`` and skip the config.yaml conflict check."""
    project, config_path = _write_project(
        tmp_path,
        "plugins:\n  - name: MyExt\n    package: deerflow-extension-baked\n    use: baked_extension:install\n    enabled: true\n",
    )
    monkeypatch.setattr(overlay, "_run_uv", _installer_with_entry_points("[deerflow.extensions]\nMyExt = deerflow_extension_demo:install\n"))
    manager = ExtensionManager(project, config_path=config_path)

    with pytest.raises(ValueError, match="MyExt"):
        manager.install("deerflow-extension-demo==1.2.3", yes=True)

    assert not (overlay_env / "manifest.json").exists()


def test_overlay_entry_point_matches_importlib_metadata_semantics(overlay_env, tmp_path, monkeypatch):
    """``[DEFAULT]`` stays its own group and ``%`` values are not interpolated."""
    project, config_path = _write_project(tmp_path)
    monkeypatch.setattr(
        overlay,
        "_run_uv",
        _installer_with_entry_points("[DEFAULT]\nnote = 100%safe\nshared = other_extension:install\n\n[deerflow.extensions]\nMyExt = deerflow_extension_demo:install\n"),
    )
    manager = ExtensionManager(project, config_path=config_path)

    installed = manager.install("deerflow-extension-demo==1.2.3", yes=True)

    assert installed.name == "MyExt"
    assert installed.use == "deerflow_extension_demo:install"
    assert _manifest(overlay_env)["extensions"][0]["name"] == "MyExt"


def test_list_configured_allows_missing_config_yaml_in_overlay_mode(overlay_env, tmp_path, monkeypatch):
    project, config_path = _write_project(tmp_path)
    config_path.unlink()
    monkeypatch.setattr(overlay, "_run_uv", _installer(_default_packages(), []))
    manager = ExtensionManager(project, config_path=config_path)
    manager.install("deerflow-extension-demo==1.2.3", yes=True)

    assert [item.name for item in manager.list_configured()] == ["demo"]

    monkeypatch.delenv(overlay.OVERLAY_ENV)
    with pytest.raises(FileNotFoundError, match="config not found"):
        ExtensionManager(project, config_path=config_path).list_configured()
